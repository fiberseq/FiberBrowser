"""
FiberBrowser Client for Jupyter Integration

Connect to a running FiberBrowser instance and interact with it from Jupyter.
Provides full scripting access to navigation, datasets, sessions, tracks,
clustering, peak scanning, sorting, overlays, and more.

Example usage:
    from browser_client import BrowserClient

    # Connect to running browser. A local FiberBrowser requires its per-launch
    # access token; the client finds it in ~/.fiberhmm/browser_runtime.json
    # (written by the server), or pass the printed link or token=...
    client = BrowserClient("http://localhost:8000")
    # client = BrowserClient("http://localhost:8000/?token=...")

    # Get current view
    region = client.get_region()
    reads_df = client.get_reads()

    # Analyze and highlight
    interesting = reads_df[reads_df['n_footprints'] > 5]['read_id'].tolist()
    client.highlight_reads(interesting, color='red', label='High FP count')

    # Custom ordering
    client.set_read_order(interesting)  # Put these at top

    # Navigate
    client.goto('chr1', 10000, 20000)

    # Dataset & session management
    client.add_dataset(path='/path/to/data.bb')
    client.save_session('my_session.json')
    client.load_session('my_session.json')

    # Analysis
    peaks = client.scan_peaks()
    result = client.cluster(peak_indices=[0, 1, 2], k=3)
"""
from __future__ import annotations

import json
import math
import os
import re
import uuid
import requests
from typing import List, Dict, Optional, Union, Any, Tuple, TYPE_CHECKING, Sequence

if TYPE_CHECKING:
    import pandas as pd
    import numpy as np
    from PIL import Image as PILImage

TOKEN_HEADER = "X-FiberBrowser-Token"


def _split_token(url: str) -> Tuple[str, Optional[str]]:
    """(base URL without query, token from its ?token= parameter)."""
    from urllib.parse import parse_qs, urlsplit
    parts = urlsplit(url)
    token = (parse_qs(parts.query).get("token") or [None])[0]
    base = f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.scheme else url.split("?", 1)[0]
    return base.rstrip("/"), token


def _token_from_runtime_file(url: str) -> Optional[str]:
    """The token a local server on this URL's port recorded for this user
    (~/.fiberhmm/browser_runtime.json, or FIBERBROWSER_RUNTIME_FILE)."""
    import os
    from urllib.parse import urlsplit
    try:
        port = urlsplit(url).port or 80
    except ValueError:
        return None
    path = os.path.expanduser(os.environ.get(
        "FIBERBROWSER_RUNTIME_FILE", os.path.join("~", ".fiberhmm", "browser_runtime.json")))
    try:
        with open(path) as handle:
            entry = (json.load(handle).get("servers") or {}).get(str(port)) or {}
    except (OSError, ValueError, AttributeError):
        return None
    if not _pid_alive(entry.get("pid")):
        return None  # a server that has exited left a stale entry
    return entry.get("token") or None


def _pid_alive(pid) -> bool:
    """Whether a process exists, without signalling it (os.kill(pid, 0) would
    terminate it on Windows)."""
    import os
    import sys
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# Lazy imports - only load when needed
_pd = None
_np = None

PEAK_BED_COLUMNS = [
    "chrom",
    "start",
    "end",
    "name",
    "bed_score",
    "strand",
    "rule_id",
    "rule_name",
    "source",
    "layer",
    "signal_score",
    "threshold",
    "selected",
    "mode",
    "is_custom",
    "color",
]

READ_STATS_TSV_COLUMNS = [
    "read_id",
    "dataset_id",
    "aligned_span",
    "footprint_count",
    "avg_footprint_size",
    "accessibility_pct",
    "methyl_count",
    "methyl_pct",
    "mapq",
    "strand",
    "viewer_order",
]

LEGACY_PRIMARY_DATASET_ID = "primary"

# The browser's default Min footprints (the toolbar's Filter group): reads with fewer footprint calls, and reads
# without footprint calls, are hidden until it is lowered. Figures drawn with no browser tab use it too.
DEFAULT_MIN_FOOTPRINTS = 5
#: Hide terminal gaps' Max gap (bp) at the browser's default (on, 500 bp; readPolicyKey DEFAULT_MAX_TERMINAL_GAP).
DEFAULT_MAX_TERMINAL_GAP = 500


def min_footprints_sentence(min_footprints: Optional[int]) -> str:
    """What a Min footprints value does, in the toolbar's words ("Min footprints 5 (default): ...")."""
    if min_footprints is None:
        min_footprints = DEFAULT_MIN_FOOTPRINTS
    value = int(min_footprints)
    if value < 0:
        return "All reads, including uncalled: every read is shown, including reads without footprint calls."
    note = " (default)" if value == DEFAULT_MIN_FOOTPRINTS else ""
    if value == 0:
        return f"Min footprints 0{note}: reads without footprint calls are hidden; every read with a call is shown."
    return (f"Min footprints {value}{note}: reads with fewer than {value} footprint calls, and reads without "
            "footprint calls, are hidden.")

PRIMER_ORDER_FORMATS = {
    "idt": {
        "filename": "primer_order_idt.csv",
        "mime_type": "text/csv",
    },
    "genewiz": {
        "filename": "primer_order_genewiz.csv",
        "mime_type": "text/csv",
    },
    "eurofins": {
        "filename": "primer_order_eurofins_plate.csv",
        "mime_type": "text/csv",
    },
    "sigma": {
        "filename": "primer_order_sigma.csv",
        "mime_type": "text/csv",
    },
    "generic": {
        "filename": "primer_order_generic.csv",
        "mime_type": "text/csv",
    },
    "fasta": {
        "filename": "primer_order.fasta",
        "mime_type": "text/plain",
    },
}

ANALYSIS_PANEL_TYPES: Tuple[str, ...] = (
    "cluster-detail",
    "cluster-features",
    "co-accessibility",
    "footprint-analysis",
    "peak-detection",
    "transcription-state",
    "colormap",
    "read-stats",
    "track-browser",
    "annotations",
    "contact-map",
    "primer-design",
    "capture",
    "history",
    "circular-genome",
    "dataset-layout",
    "nucleosomes",
    "accessibility",
    "sequence-search",
    "variants",
    "insertion-lens",
    "graph-view",
    "feature-hub",
    "quantify-window",
)

ANALYSIS_PANEL_ALIASES = {
    "quantify": "quantify-window",
    "quantify-window": "quantify-window",
    "window-quant": "quantify-window",
    "cluster": "cluster-detail",
    "clusters": "cluster-detail",
    "cluster-detail": "cluster-detail",
    "cluster-features": "cluster-features",
    "analysis-rules": "cluster-features",
    "rules": "cluster-features",
    "coacc": "co-accessibility",
    "co-access": "co-accessibility",
    "co-accessibility": "co-accessibility",
    "footprint": "footprint-analysis",
    "footprints": "footprint-analysis",
    "footprint-analysis": "footprint-analysis",
    "peak": "peak-detection",
    "peaks": "peak-detection",
    "peak-detection": "peak-detection",
    "transcription": "transcription-state",
    "transcription-state": "transcription-state",
    "labeling": "colormap",
    "labels": "colormap",
    "quality": "colormap",
    "labeling-quality": "colormap",
    "colormap": "colormap",
    "read-stats": "read-stats",
    "reads": "read-stats",
    "stats": "read-stats",
    "tracks": "track-browser",
    "track-browser": "track-browser",
    "annotation": "annotations",
    "annotations": "annotations",
    "contact": "contact-map",
    "contact-map": "contact-map",
    "dafc": "contact-map",
    "microc": "contact-map",
    "primer": "primer-design",
    "primers": "primer-design",
    "primer-design": "primer-design",
    "capture": "capture",
    "history": "history",
    "genome": "circular-genome",
    "genome-navigator": "circular-genome",
    "navigator": "circular-genome",
    "circular": "circular-genome",
    "circular-genome": "circular-genome",
    "plasmid": "circular-genome",
    "plasmids": "circular-genome",
    "layout": "dataset-layout",
    "dataset-layout": "dataset-layout",
    "nuc": "nucleosomes",
    "nucleosome": "nucleosomes",
    "nucleosomes": "nucleosomes",
    "find-sequence": "sequence-search",
    "sequence": "sequence-search",
    "sequence-search": "sequence-search",
    "snps": "variants",
    "svs": "variants",
    "genotype": "variants",
    "variants": "variants",
    # 3.2.1: the Insertion lens is Variants › Inspect › Reads (Identify: Inspect › Sequence). These names open the
    # Variants panel there (open_panel says so in its reply's "note"); `insertion-lens` stays a known panel type.
    "insertion": "variants",
    "insertions": "variants",
    "insertion-lens": "variants",
    "lens": "variants",
    "identify": "variants",
    "graph": "graph-view",
    "graph-view": "graph-view",
    "hub": "feature-hub",
    "feature-hub": "feature-hub",
    # NFRs (the lab pack's panel). With the hub workspace flag on (3.2), these three panel types are the hub's Find
    # tabs: open_panel('footprint-analysis' | 'accessibility' | 'nucleosomes') opens the docked hub at the tab.
    "nfr": "accessibility",
    "nfrs": "accessibility",
    "nfr-families": "accessibility",
    "accessibility": "accessibility",
    "footprint-classes": "footprint-analysis",
}

# The names that open Variants at Inspect (3.2.1): the retired Insertion lens panel's. open_panel sends the retired
# panel type, which the browser opens as Variants › Inspect › Reads (with ?variants_classic=1: the lens panel, as 3.2.0).
VARIANTS_INSPECT_ALIASES: Tuple[str, ...] = ("insertion-lens", "insertion", "insertions", "lens", "identify")
VARIANTS_INSPECT_NOTE = (
    "FiberBrowser 3.2.1: the Insertion lens is Variants › Inspect › Reads (Identify is Inspect › Sequence, Insertions "
    "in view is Find › Insertions), so this opens the Variants panel at Inspect. A browser with ?variants_classic=1 "
    "opens the Insertion lens panel as in 3.2.0.")

# Plots and the feature hub's workspace cover the reads: they are workspaces (BrowserClient.set_workspace), not panels.
WORKSPACES: Tuple[str, ...] = ("browser", "plots", "hub")

def _ensure_pandas():
    global _pd
    if _pd is None:
        try:
            import pandas
            _pd = pandas
        except ImportError:
            raise ImportError(
                "pandas is required for this function. "
                "Install it with: pip install pandas"
            )
    return _pd

# Columns of the per-read projection table (the Projection tab's Export
# writes the same ones; the x/y columns are named after the method).
PROJECTION_TABLE_COLUMNS = ("read_name", "dataset", "strand", "alignment_strand", "cluster",
                            "{method}_x", "{method}_y", "embedded")


def projection_table_from_response(response: dict):
    """A /api/cluster_projection response as a per-read DataFrame.

    Columns: read_name, dataset, strand (DAF CT/GA, '' when unknown),
    alignment_strand (+/-), cluster, <method>_x, <method>_y, embedded (False
    for reads placed by their nearest embedded reads above the t-SNE cap).
    The map's parameters (method, seed, perplexity, neighbours, feature
    digest, region, ...) are in ``df.attrs["projection"]``.
    """
    pd = _ensure_pandas()
    method = str(response.get("method") or "projection")
    n = len(response.get("read_ids") or [])
    strands = response.get("strands") or [""] * n
    alignment = response.get("alignment_strands") or [""] * n
    embedded = response.get("embedded")
    columns = [c.format(method=method) for c in PROJECTION_TABLE_COLUMNS]
    df = pd.DataFrame({
        columns[0]: list(response.get("read_ids") or []),
        columns[1]: list(response.get("dataset_ids") or []),
        columns[2]: list(strands),
        columns[3]: list(alignment),
        columns[4]: list(response.get("labels_before") or []),
        columns[5]: list(response.get("coords_x") or []),
        columns[6]: list(response.get("coords_y") or []),
        columns[7]: list(embedded) if embedded is not None else [True] * n,
    }, columns=columns)
    params = dict(response.get("projection_params") or {})
    params.setdefault("method", method)
    params.setdefault("random_state", response.get("projection_random_state"))
    params.setdefault("sample_seed", response.get("sample_seed"))
    if response.get("skipped_datasets"):
        params["skipped_datasets"] = list(response["skipped_datasets"])
    df.attrs["projection"] = params
    return df


def write_projection_table(df, path: str) -> str:
    """Write a projection table as TSV with its parameters as '# key: value' header lines."""
    params = dict(getattr(df, "attrs", {}).get("projection") or {})
    lines = ["# fiberbrowser_export: read_projection"]
    for key in sorted(params):
        value = params[key]
        # As the browser's Export writes them.
        if value is None:
            value = ""
        elif isinstance(value, bool):
            value = "true" if value else "false"
        elif isinstance(value, (dict, list)):
            value = json.dumps(value, sort_keys=True)
        lines.append(f"# {key}: {value}")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
        df.to_csv(handle, sep="\t", index=False, lineterminator="\n")
    return path


def read_projection_table(path: str):
    """Read a projection table written by FiberBrowser (Export or write_projection_table)."""
    pd = _ensure_pandas()
    params = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if not line.startswith("#"):
                break
            key, _, value = line[1:].strip().partition(": ")
            params[key] = value
    df = pd.read_csv(path, sep="\t", comment="#", keep_default_na=False)
    df.attrs["projection"] = params
    return df


def _ensure_numpy():
    global _np
    if _np is None:
        try:
            import numpy
            _np = numpy
        except ImportError:
            raise ImportError(
                "numpy is required for this function. "
                "Install it with: pip install numpy"
            )
    return _np


def _install_read_policy(session, client):
    """Make every request of ``session`` to the server's /api/ carry ``client``'s read policy
    (``BrowserClient.set_read_policy``) unless the call gave its own value (audit 63 B-H11)."""
    import weakref
    request = getattr(session, "request", None)
    if request is None:
        return session
    ref = weakref.ref(client)

    def request_with_policy(method, url, params=None, json=None, **kwargs):
        owner = ref()
        if owner is not None:
            url, params, json = owner._with_read_policy(url, params, json)
        return request(method, url, params=params, json=json, **kwargs)
    session.request = request_with_policy
    return session


class CheckpointError(RuntimeError):
    """Structured error raised when a checkpoint capture or restore is refused."""

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        status_code: int = 409,
        remediation: str = "",
        details: Optional[dict] = None,
        body: Optional[dict] = None,
    ) -> None:
        self.code = code or "checkpoint_error"
        self.status_code = int(status_code)
        self.remediation = remediation
        self.details = dict(details or {})
        self.body = dict(body or {})
        full = f"{message} ({remediation})" if remediation else message
        super().__init__(full)


class BrowserClient:
    """Client for interacting with a running FiberBrowser instance."""
    ANALYSIS_PANEL_TYPES = ANALYSIS_PANEL_TYPES
    ANALYSIS_PANEL_ALIASES = ANALYSIS_PANEL_ALIASES
    VARIANTS_INSPECT_ALIASES = VARIANTS_INSPECT_ALIASES
    VARIANTS_INSPECT_NOTE = VARIANTS_INSPECT_NOTE
    
    def __init__(self, url: str = "http://localhost:8000", token: Optional[str] = None,
                 workspace: Optional[str] = None):
        """
        Connect to a FiberBrowser instance.
        
        Args:
            url: Base URL of the running browser server. The link the server
                prints (``http://localhost:8000/?token=...``) works too.
            token: The server's access token. Default: the ``?token=`` of
                ``url``, else ``FIBERBROWSER_TOKEN``, else the token the local
                server on that port recorded in ``~/.fiberhmm/browser_runtime.json``.
            workspace: Optional independent workspace ID (``ws-...``) to target
                instead of the server's default workspace.
        """
        import os
        self.url, url_token = _split_token(url)
        self.token = token or url_token or os.environ.get("FIBERBROWSER_TOKEN") or _token_from_runtime_file(self.url)
        self.workspace = workspace
        self._project_id: Optional[str] = None
        self._session = None
        self._http_session()
        self._check_connection()
    
    def _check_connection(self):
        """Verify connection to browser."""
        try:
            r = self._session.get(f"{self.url}/api/status", timeout=5)
            if r.status_code == 401:
                raise ConnectionError(
                    f"FiberBrowser at {self.url} needs its access token. Pass the link it printed "
                    f"(BrowserClient('{self.url}/?token=...')) or token=..., or run the client as the "
                    f"same user as the server (it reads ~/.fiberhmm/browser_runtime.json)."
                )
            r.raise_for_status()
        except requests.exceptions.RequestException as e:
            raise ConnectionError(
                f"Cannot connect to FiberBrowser at {self.url}. "
                f"Make sure the browser is running (python browser.py ...)\n"
                f"Error: {e}"
            )

    def _http_session(self):
        """Return the persistent HTTP session, recreating it after close() if needed."""
        session = getattr(self, "_session", None)
        if session is None:
            session = _install_read_policy(requests.Session(), self)
            token = getattr(self, "token", None)
            if token:
                session.headers[TOKEN_HEADER] = token
            workspace = getattr(self, "workspace", None)
            if workspace:
                session.headers["X-FiberBrowser-Sandbox"] = str(workspace)
            self._session = session
        return session

    def _get_response(self, endpoint: str, params: dict = None, timeout: int = 60):
        """Make a GET request and return the raw response object."""
        r = self._http_session().get(f"{self.url}{endpoint}", params=params, timeout=timeout)
        r.raise_for_status()
        return r

    def _post_response(
        self,
        endpoint: str,
        data: dict = None,
        params: dict = None,
        timeout: int = 60,
        files: dict = None,
        headers: dict = None,
    ):
        """Make a POST request and return the raw response object."""
        kwargs = {"params": params, "timeout": timeout}
        if headers:
            kwargs["headers"] = headers
        if files is not None:
            kwargs["files"] = files
        else:
            kwargs["json"] = data
        r = self._http_session().post(f"{self.url}{endpoint}", **kwargs)
        r.raise_for_status()
        return r
    
    def _get(self, endpoint: str, params: dict = None) -> dict:
        """Make GET request to browser API."""
        return self._get_response(endpoint, params=params, timeout=30).json()
    
    def _post(self, endpoint: str, data: dict = None, params: dict = None, headers: dict = None) -> dict:
        """Make POST request to browser API."""
        return self._post_response(endpoint, data=data, params=params, timeout=30, headers=headers).json()
    
    def _delete(self, endpoint: str, params: dict = None, headers: dict = None) -> dict:
        """Make DELETE request to browser API."""
        kwargs: dict = {"params": params, "timeout": 30}
        if headers:
            kwargs["headers"] = headers
        r = self._http_session().delete(f"{self.url}{endpoint}", **kwargs)
        r.raise_for_status()
        return r.json()

    def _get_bytes(self, endpoint: str, params: dict = None, timeout: int = 60) -> bytes:
        """Make GET request to a binary browser API endpoint."""
        return self._get_response(endpoint, params=params, timeout=timeout).content

    def _post_bytes(self, endpoint: str, data: dict = None, params: dict = None, timeout: int = 60) -> bytes:
        """Make POST request to a binary browser API endpoint."""
        return self._post_response(endpoint, data=data, params=params, timeout=timeout).content

    @staticmethod
    def _comma_param(values: Optional[Union[str, Sequence[str]]]) -> Optional[str]:
        """Normalize list-like API params to the comma format used by FastAPI routes."""
        if values is None:
            return None
        if isinstance(values, str):
            return values
        return ",".join(str(v) for v in values)

    @staticmethod
    def _read_ids_by_dataset_param(values: Optional[Dict[str, Sequence[str]]]) -> Optional[str]:
        """Normalize dataset-scoped read IDs to the JSON query-param format."""
        if not values:
            return None
        scoped = {
            str(dataset_id): [str(read_id) for read_id in read_ids if str(read_id)]
            for dataset_id, read_ids in values.items()
        }
        return json.dumps(scoped) if scoped else None

    def _add_read_scope_params(
        self,
        params: dict,
        read_ids: Optional[Sequence[str]] = None,
        read_ids_by_dataset: Optional[Dict[str, Sequence[str]]] = None,
    ) -> None:
        # An explicit empty selection (read_ids=[]) means no reads, not every
        # read: a query string can't carry an empty list, so it goes as an empty
        # scope per targeted dataset (all loaded datasets when none is named).
        if read_ids is not None and not isinstance(read_ids, str) and len(read_ids) == 0 \
                and read_ids_by_dataset is None:
            targets = [d for d in str(params.get('dataset_ids') or '').split(',') if d]
            if not targets:
                targets = [str(d.get('id')) for d in self.get_datasets() if d.get('id')]
            if targets:
                read_ids_by_dataset = {dataset_id: [] for dataset_id in targets}
            read_ids = None
        read_ids_param = self._comma_param(read_ids)
        if read_ids_param:
            params['read_ids'] = read_ids_param
        read_ids_by_dataset_param = self._read_ids_by_dataset_param(read_ids_by_dataset)
        if read_ids_by_dataset_param:
            params['read_ids_by_dataset'] = read_ids_by_dataset_param

    @staticmethod
    def _list_param(values: Optional[Union[str, Sequence[str]]]) -> Optional[List[str]]:
        """Normalize list-like request-body values to a JSON list."""
        if values is None:
            return None
        if isinstance(values, str):
            return [values]
        return [str(v) for v in values]

    # The read track's read policy, as the browser's toggles set it: duplicates and QC-fail reads hidden unless
    # shown, reads without footprint calls hidden unless "All reads, including uncalled", and the footprint-quality
    # gate. ``set_read_policy`` sets the client's defaults; each read method also takes them per call.
    READ_POLICY_KEYS = ("include_duplicates", "include_qcfail", "hide_uncalled", "min_fp_quality", "min_footprints",
                        "spanning", "signal_filters", "max_terminal_gap")
    SIGNAL_FILTER_KEYS = ("hideBackground", "excludeUnscored", "requireDetectable", "requireStructure")

    def set_read_policy(self, include_duplicates: Optional[bool] = None, include_qcfail: Optional[bool] = None,
                        hide_uncalled: Optional[bool] = None, min_fp_quality: Optional[int] = None,
                        reset: bool = False, sync_browser: bool = False, *,
                        min_footprints: Optional[int] = None, spanning: Optional[bool] = None,
                        signal_filters: Optional[Dict[str, bool]] = None,
                        max_terminal_gap: Optional[int] = None) -> dict:
        """Set the read policy every request of this client sends by default: the read track's read filters.

        Every read and analysis method (``get_reads``, ``get_compact_reads``, ``get_all_reads``,
        ``get_read_stats``, ``get_coverage``, ``cluster``, ``scan_peaks``, footprint and co-accessibility analyses,
        figures, ...) sends these with its request unless the call passes its own value for one of them, so it
        uses the reads the browser shows under these filters. A value left ``None`` is not sent (the server's
        default, the browser's: duplicates and QC-fail reads hidden, uncalled reads hidden, Min footprints 5, no
        footprint-quality gate, every read overlapping the region, no signal filter).

        Args:
            include_duplicates / include_qcfail: show duplicate (0x400) / QC-fail (0x200) reads.
            hide_uncalled: False is "All reads, including uncalled" (as ``min_footprints=-1``).
            min_fp_quality: Min footprint quality (0-255; 0 off).
            min_footprints: Min footprints per read (0: every called read; -1: all reads, including uncalled).
            spanning: Spanning reads only (a read must cover the whole region).
            signal_filters: the signal filters (``hideBackground``, ``excludeUnscored``, ``requireDetectable``,
                ``requireStructure``: True to apply).
            max_terminal_gap: Hide terminal gaps' Max gap (bp): a read whose first or last call lies further than
                this from its alignment end is left out (0: Hide terminal gaps off; the browser's default 500).

        ``reset=True`` forgets the earlier policy first. ``sync_browser=True`` also sets the open browser's
        toggles (:meth:`set_read_filters`). Returns the policy.

        Example::

            b.set_read_policy(include_qcfail=True, hide_uncalled=False)   # all reads, QC-fail shown
            reads = b.get_compact_reads()                                  # uses it
        """
        policy = {} if reset else dict(getattr(self, "_read_policy", None) or {})
        if min_footprints is not None and int(min_footprints) < -1:
            raise ValueError("min_footprints must be -1 (all reads, including uncalled) or more")
        if min_fp_quality is not None and not 0 <= int(min_fp_quality) <= 255:
            raise ValueError("min_fp_quality must be 0-255")
        if max_terminal_gap is not None and int(max_terminal_gap) < 0:
            raise ValueError("max_terminal_gap must be 0 (off) or more")
        if signal_filters is not None:
            unknown = set(signal_filters) - set(self.SIGNAL_FILTER_KEYS)
            if unknown:
                raise ValueError(f"signal_filters: unknown filter(s) {', '.join(sorted(unknown))}")
            # The server's names (hideBackground, ...): a snake-case alias the Variants methods accept is stored by
            # the name the server reads (merge audit 63 Codex 321 r1: 3.1.4's names + 3.2.1's aliases).
            names = self.SIGNAL_FILTER_KEYS if isinstance(self.SIGNAL_FILTER_KEYS, dict) else {}
            signal_filters = {names.get(k, k): v for k, v in signal_filters.items()}
        given = {"include_duplicates": include_duplicates, "include_qcfail": include_qcfail,
                 "hide_uncalled": hide_uncalled, "min_fp_quality": min_fp_quality, "min_footprints": min_footprints,
                 "spanning": spanning, "signal_filters": signal_filters, "max_terminal_gap": max_terminal_gap}
        for key, value in given.items():
            if value is None:
                continue
            if key in ("min_fp_quality", "min_footprints", "max_terminal_gap"):
                policy[key] = int(value)
            elif key == "signal_filters":
                policy[key] = {k: True for k in self.SIGNAL_FILTER_KEYS if value.get(k)}
            else:
                policy[key] = bool(value)
        if policy.get("min_footprints") == -1:
            policy["hide_uncalled"] = False      # "All reads, including uncalled"
        elif min_footprints is not None and hide_uncalled is None and policy.get("hide_uncalled") is False:
            policy.pop("hide_uncalled")          # a threshold again: uncalled reads hidden (the server's default)
        if sync_browser and (spanning is not None or signal_filters is not None or max_terminal_gap is not None):
            # Checked before the client's policy changes (Codex r1): the browser's toolbar is not set from here.
            raise ValueError("sync_browser sets the browser's Min footprints, footprint quality and duplicate / "
                             "QC-fail toggles; set Spanning reads only, Max gap and the signal filters in the browser")
        self._read_policy = policy
        if sync_browser and any(k in policy for k in ("include_duplicates", "include_qcfail", "min_fp_quality",
                                                         "min_footprints", "hide_uncalled")):
            self.set_read_filters(
                show_duplicates=policy.get("include_duplicates"), show_qc_fail=policy.get("include_qcfail"),
                min_fp_quality=policy.get("min_fp_quality"),
                min_footprints=policy.get("min_footprints") if policy.get("min_footprints", -1) >= 0 else None,
                all_reads=(not policy["hide_uncalled"]) if "hide_uncalled" in policy else None,
            )
        return dict(policy)

    def _policy_query(self) -> Dict[str, str]:
        """The client's read policy as request query parameters (the browser's names; only the keys set)."""
        policy = self.get_read_policy()
        out: Dict[str, str] = {}
        for key in ("include_duplicates", "include_qcfail", "spanning"):
            if key in policy:
                out[key] = str(bool(policy[key])).lower()
        # The call rule always, at the browser's default when unset (Codex r2 H2: the compact routes default to 0,
        # the analyses to 5; the client documents 5).
        mf, hide = self._call_rule()
        out["min_footprints"] = str(mf)
        if not hide:
            out["hide_uncalled"] = "false"
        if int(policy.get("min_fp_quality") or 0) > 0:
            out["min_fp_quality"] = str(int(policy["min_fp_quality"]))
        if "max_terminal_gap" in policy:
            out["max_terminal_gap"] = str(int(policy["max_terminal_gap"]))
        signal = policy.get("signal_filters") or {}
        if any(signal.values()):
            out["signal_filters"] = json.dumps({k: True for k, v in signal.items() if v}, sort_keys=True)
        return out

    def _with_read_policy(self, url: str, params, body):
        """(url, params, body) of a request to ``url`` with the client's read policy: every /api/ request carries it
        unless the call gave its own value. A policy key the call left None (``spanning=None``) takes the client's
        value, else is dropped (the server's default)."""
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
        parts = urlsplit(str(url))
        if not parts.path.startswith("/api/"):
            return url, params, body
        if params is not None and not isinstance(params, dict):
            return url, params, body     # (a list of pairs: the caller's own, untouched)
        params = dict(params or {})
        policy_keys = ("spanning", "min_footprints", "hide_uncalled", "min_fp_quality", "include_duplicates",
                       "include_qcfail", "signal_filters", "max_terminal_gap")
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        kept = [(k, v) for k, v in pairs if not (k in policy_keys and v.lower() == "none")]
        if len(kept) != len(pairs):      # a method's f"spanning={spanning}" with spanning None
            url = urlunsplit(parts._replace(query=urlencode(kept)))
        in_url = {k for k, _ in kept}
        policy = self._policy_query()
        for key in policy_keys:
            if key in params and (params[key] is None or str(params[key]).lower() == "none"):
                params.pop(key)
            if isinstance(body, dict) and key in body and body[key] is None:
                body = dict(body)
                body.pop(key)
                if key in policy and key in ("spanning", "min_footprints"):
                    body[key] = (policy[key] == "true") if key == "spanning" else int(policy[key])
        explicit_min = params.get("min_footprints")
        if explicit_min is None and isinstance(body, dict):
            explicit_min = body.get("min_footprints")
        if explicit_min is None:      # (a threshold on the URL is the call's too: Codex 321 r1 #5, final 3.1.4 audit #9)
            explicit_min = next((v for k, v in kept if k == "min_footprints"), None)
        for key, value in policy.items():
            if key in params or key in in_url:
                continue
            if key == "hide_uncalled" and explicit_min is not None:
                continue          # the call's own threshold decides the uncalled rule (-1: All reads; else called)
            params[key] = value
        return url, params, body

    def _spanning_param(self, spanning: Optional[bool]) -> str:
        """A method's ``spanning`` as a query value: the call's, else the client's read policy, else off."""
        if spanning is None:
            spanning = self.get_read_policy().get("spanning", False)
        return str(bool(spanning)).lower()

    def get_read_policy(self) -> dict:
        """The read policy set with :meth:`set_read_policy` (empty: the server's defaults)."""
        return dict(getattr(self, "_read_policy", None) or {})

    DEFAULT_MIN_FOOTPRINTS = 5

    def _call_rule(self, min_footprints=None, hide_uncalled=None):
        """(min_footprints, hide_uncalled) of a call, as the read track has them: the call's values first, then the
        client's read policy, then the browser's default (Min footprints 5, uncalled reads hidden). The read track
        has one rule: a threshold (uncalled reads hidden) or All reads (-1, uncalled shown); ``hide_uncalled=False``
        is All reads whatever threshold comes with it, for every method (Codex r2 M2)."""
        if min_footprints is not None:
            m = int(min_footprints)
            if m < 0 or hide_uncalled is False:
                return -1, False
            return m, True
        if hide_uncalled is False:
            return -1, False
        policy = self.get_read_policy()
        stored = policy.get("min_footprints")
        if hide_uncalled is None and policy.get("hide_uncalled") is False:
            return -1, False
        return (int(stored) if stored is not None and int(stored) >= 0 else self.DEFAULT_MIN_FOOTPRINTS), True

    def _read_policy_values(self, include_duplicates=None, include_qcfail=None, hide_uncalled=None,
                            min_fp_quality=None, min_footprints=None) -> dict:
        """This call's read policy: the call's values over the client's, the call rule always resolved (the
        browser's default when neither says: Codex r2 H2); other keys None: not sent."""
        policy = self.get_read_policy()
        given = {"include_duplicates": include_duplicates, "include_qcfail": include_qcfail,
                 "min_fp_quality": min_fp_quality}
        out = {k: (v if v is not None else policy.get(k)) for k, v in given.items()}
        out["min_footprints"], hide = self._call_rule(min_footprints, hide_uncalled)
        if not hide:
            out["hide_uncalled"] = False      # (hidden is every route's default: not sent)
        return {k: v for k, v in out.items() if v is not None}

    def _add_read_policy_params(self, params: dict, include_quality: bool = True, **values) -> dict:
        """Add the read policy to query params (booleans as true/false)."""
        for key, value in self._read_policy_values(**values).items():
            if key == "min_fp_quality":
                if include_quality and "min_fp_quality" not in params and int(value) > 0:
                    params[key] = int(value)
            elif key == "min_footprints":
                params[key] = int(value)          # the resolved rule (the call's own value resolves to itself)
            else:
                params[key] = str(bool(value)).lower()
        return params

    @classmethod
    def _layer_names_param(cls, values: Optional[Union[str, Sequence[str]]]) -> Optional[str]:
        """Normalize layer-name params through user-facing annotation aliases."""
        if values is None:
            return None
        raw_values: Sequence[Any]
        if isinstance(values, str):
            raw_values = values.split(",")
        else:
            raw_values = values
        names: List[str] = []
        seen = set()
        for value in raw_values:
            normalized = cls._normalize_annotation_layer(value)
            if normalized and normalized not in seen:
                names.append(normalized)
                seen.add(normalized)
        return ",".join(names) if names else None

    @classmethod
    def _layer_names_list(cls, values: Optional[Union[str, Sequence[str]]]) -> Optional[List[str]]:
        """Normalize layer-name lists for JSON bodies."""
        param = cls._layer_names_param(values)
        return param.split(",") if param else None
    
    # =========================================================================
    # Query Methods
    # =========================================================================
    
    def get_region(self) -> Dict[str, Any]:
        """
        Get the current viewport region.
        
        Returns:
            dict with 'chrom', 'start', 'end' keys
        """
        return self._get("/api/jupyter/region")
    
    def get_reads(self, dataset_id: str = None, spanning: Optional[bool] = None,
                  min_footprints: Optional[int] = None, as_dataframe: bool = True,
                  sample_seed: str = None,
                  hide_uncalled: Optional[bool] = None) -> Union[pd.DataFrame, List[dict]]:
        """
        Get reads from the browser's WORKING SET (same reads used for analysis).
        
        This returns the reads that the browser uses for clustering, peak detection,
        and other analysis - ensuring consistency between what you see and analyze.
        
        Note: Returns the full working set unless the browser was launched
        with an explicit --max-working-reads safety cap.
        
        Args:
            dataset_id: Specific dataset ID (default: browser's first/current dataset)
            spanning: Only return reads that span the entire region (default: the client's read policy, else
                the browser's default, off)
            min_footprints: Min footprints per read, as the browser's control (default: the client's read
                policy, else the browser's default, 5; 0: every called read; -1: all reads, including uncalled).
                           These reads are unfiltered unless you pass it: the browser's
                           own default is 5, which its analyses use (pass 5 to get the
                           reads the read track shows by default); -1 is the browser's
                           "All reads, including uncalled".
            as_dataframe: Return as pandas DataFrame (default: True)
            sample_seed: Optional seed for reproducible backend working-set caps
            hide_uncalled: False keeps reads without footprint calls (default:
                the client's read policy, else hidden as in the browser).
        
        Returns:
            DataFrame with columns:
                - id: Read name
                - intervals: List of [start, end, size] 
                - chrom, region_start, region_end: Region info
                - n_footprints: Number of footprints
                - footprint_bases: Total footprint bases
            Or list of dicts if as_dataframe=False
            
        Additional response fields (when as_dataframe=False):
            - total_spanning: Total spanning reads before any optional safety cap
            - total_overlapping: Total overlapping reads
            - working_count: Number of reads in working set
        """
        params = {'spanning': self._spanning_param(spanning)}
        if dataset_id:
            params['dataset_id'] = dataset_id
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        # The working set always hides duplicates and QC-fail reads; only the call rule applies here.
        params['min_footprints'], hide = self._call_rule(min_footprints, hide_uncalled)
        if not hide:
            params['hide_uncalled'] = 'false'

        
        result = self._get("/api/jupyter/reads", params)
        reads = result.get('reads', [])
        
        if as_dataframe:
            pd = _ensure_pandas()
            if not reads:
                return pd.DataFrame(columns=['id', 'intervals', 'chrom', 'region_start', 'region_end', 'n_footprints', 'footprint_bases'])
            return pd.DataFrame(reads)
        return reads

    def get_jupyter_reads(self, dataset_id: str, chrom: str = None,
                          start: int = None, end: int = None,
                          sample_seed: str = None) -> dict:
        """Frontend-name wrapper for `/api/jupyter/reads`."""
        params = {'dataset_id': dataset_id}
        if chrom:
            params['chrom'] = chrom
        if start is not None:
            params['start'] = int(start)
        if end is not None:
            params['end'] = int(end)
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        return self._get("/api/jupyter/reads", params=params)
    
    def get_datasets(self) -> List[Dict[str, str]]:
        """
        Get list of loaded datasets.
        
        Returns:
            List of dicts with 'id', 'label', 'path', 'color' keys
        """
        result = self._get("/api/datasets")
        return result.get('datasets', [])

    def get_default_dataset_id(self) -> Optional[str]:
        """Return the first loaded dataset ID, or None when no dataset is loaded."""
        for dataset in self.get_datasets():
            dataset_id = dataset.get("id") if isinstance(dataset, dict) else None
            if dataset_id:
                return str(dataset_id)
        return None

    def resolve_dataset_id(self, dataset_id: str = None) -> Optional[str]:
        """Resolve omitted or legacy ``primary`` aliases to the first loaded dataset.

        Newer browser sessions use stable file-derived dataset IDs. This helper
        keeps older notebooks that pass ``dataset_id="primary"`` working
        without exposing that legacy name in new examples.
        """
        if dataset_id is not None:
            cleaned = str(dataset_id).strip()
            if cleaned and cleaned != LEGACY_PRIMARY_DATASET_ID:
                return cleaned
        return self.get_default_dataset_id() or (
            LEGACY_PRIMARY_DATASET_ID if dataset_id is not None else None
        )

    def _default_dataset_id_or_legacy(self) -> str:
        """Resolve a required dataset field without teaching new users `primary`."""
        return self.resolve_dataset_id() or LEGACY_PRIMARY_DATASET_ID

    def add_dataset(self, path: str = None, paths: List[str] = None,
                    url: str = None, label: str = None) -> dict:
        """
        Add a new dataset (BAM, BigBed file(s), or remote URL).

        Args:
            path: Local file path
            paths: List of local file paths
            url: Remote HTTP/HTTPS URL for BAM or BigBed
            label: Display label for the dataset

        Returns:
            dict with dataset info on success
        """
        data = {}
        if path:
            data['path'] = path
        if paths:
            data['paths'] = paths
        if url:
            data['url'] = url
        if label:
            data['label'] = label
        return self._post("/api/datasets/add", data)

    def add_dataset_url(self, url: str, label: str = None) -> dict:
        """Add a remote BAM/BigBed dataset via the URL convenience endpoint."""
        params = {'url': url}
        if label:
            params['label'] = label
        return self._post("/api/datasets/add_url", params=params)

    def _safety_mutation_headers(self, receipt: Optional[dict]) -> dict:
        """Build generation/project/protection headers from a safety-checkpoint receipt (R11-H11)."""
        if not isinstance(receipt, dict):
            return {}
        hdrs: dict = {}
        gen = receipt.get("workspace_generation")
        if isinstance(gen, int) and not isinstance(gen, bool) and gen >= 1:
            hdrs["X-FiberBrowser-Workspace-Generation"] = str(gen)
        pid = receipt.get("project_id") or (receipt.get("checkpoint") or {}).get("project_id")
        if isinstance(pid, str) and pid.strip():
            hdrs["X-FiberBrowser-Project-Id"] = pid.strip()
        ptok = receipt.get("protection_token")
        if isinstance(ptok, str) and ptok.strip():
            hdrs["X-FiberBrowser-Protection-Token"] = ptok.strip()
        return hdrs

    def _release_protection_best_effort(self, receipt: Optional[dict]) -> None:
        if not isinstance(receipt, dict):
            return
        ptok = receipt.get("protection_token")
        if not isinstance(ptok, str) or not ptok.strip():
            return
        pid = receipt.get("project_id") or (receipt.get("checkpoint") or {}).get("project_id")
        try:
            self._checkpoint_request(
                "POST",
                "/api/checkpoints/release-protection",
                data={"protection_token": ptok.strip(), **({"project_id": pid} if pid else {})},
            )
        except Exception:
            pass

    def remove_dataset(self, dataset_id: str, *, safety_checkpoint: bool = True) -> dict:
        """
        Remove a dataset.

        Args:
            dataset_id: ID of the dataset to remove
            safety_checkpoint: When True (default), saves an automatic safety
                checkpoint before removing the dataset and binds the request to
                its workspace generation and project (R10-H08, R11-H11).
        """
        receipt = None
        if safety_checkpoint:
            receipt = self._maybe_safety_checkpoint(
                f"Before removing dataset {dataset_id}",
                reason="before_dataset_remove",
                wait_for_browser=True,
                timeout=30.0,
                skip_if_empty=True,
            )
        hdrs = self._safety_mutation_headers(receipt)
        try:
            if hdrs:
                return self._delete(f"/api/datasets/{dataset_id}", headers=hdrs)
            return self._delete(f"/api/datasets/{dataset_id}")
        except BaseException:
            self._release_protection_best_effort(receipt)
            raise

    def refresh_dataset_capabilities(self, dataset_id: str = None) -> dict:
        """
        Re-detect a loaded dataset's available layers and clear stale read caches.

        Useful after loading older saved sessions or when BAM/BigBed companion
        layer metadata looks stale in the browser.
        """
        target_id = dataset_id or self.get_default_dataset_id()
        if not target_id:
            return {"success": False, "error": "No loaded dataset to refresh"}
        return self._post(f"/api/datasets/{target_id}/refresh_capabilities", {})

    # =========================================================================
    # Session Management
    # =========================================================================

    def save_session(self, filepath: str, chrom: str = None,
                     start: int = None, end: int = None,
                     include_frontend_state: bool = True,
                     include_checkpoints: bool = False) -> dict:
        """
        Export the current browser session to a JSON file.

        Args:
            filepath: Path to write the session JSON file
            chrom: Chromosome (auto-detected from current view if omitted)
            start: Start position
            end: End position
            include_frontend_state: Include the browser-synced UI/settings
                snapshot so Python-saved sessions preserve seeds, locked peaks,
                footprint rules, quality filters, panel layout, and carts.
            include_checkpoints: When True, writes a v3.0 session file containing
                all retained checkpoints of the current project alongside the
                active state.

        Returns:
            dict with session data
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        data = {'chrom': chrom, 'start': int(start), 'end': int(end)}
        if include_checkpoints:
            data['include_checkpoints'] = True
        if include_frontend_state:
            # The open browser's full state (clusters, panels, colors...) when
            # it has reported one; otherwise the Python-synced settings.
            try:
                live = self._get("/api/render/live_state", {"full": "true"})
            except requests.HTTPError:  # e.g. public mode
                live = {}
            data['frontend_state'] = live.get('frontend_state') or self.get_browser_settings()
        result = self._post("/api/session/export", data)
        if not isinstance(result, dict) or result.get("success") is False or (
            "version" not in result and "viewport" not in result and "active" not in result
        ):
            err_msg = (
                result.get("detail") or result.get("message") or result.get("error")
                if isinstance(result, dict) else "Invalid session export payload"
            )
            raise RuntimeError(f"Session export failed: {err_msg}")
        if include_checkpoints:
            serialized = json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        else:
            serialized = json.dumps(result, indent=2, ensure_ascii=False).encode("utf-8")
        if len(serialized) > 200 * 1024 * 1024:
            raise RuntimeError(
                f"Exported session JSON ({len(serialized)} bytes) exceeds the 200 MiB session file limit; "
                "delete unused checkpoints or call save_session(..., include_checkpoints=False)."
            )
        target = os.path.abspath(filepath)
        parent = os.path.dirname(target) or "."
        os.makedirs(parent, exist_ok=True)
        import tempfile
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp-session-", dir=parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(serialized)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, target)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return result

    def check_session_files(self, filepath: str, search_root: str = None,
                            mapping: dict = None) -> dict:
        """List a session's input files and whether each exists on this computer.

        Pass ``search_root`` to look for missing files under a folder (e.g.
        where the data now lives). The returned ``mapping`` (saved path →
        found path) can be given to :meth:`load_session`.
        """
        with open(filepath) as f:
            session = json.load(f)
        body = {'session': session}
        if search_root:
            body['search_root'] = search_root
        if mapping:
            body['mapping'] = mapping
        return self._post("/api/session/check_files", body)

    def _record_project_id(self, payload: Any) -> Optional[str]:
        """Track the active checkpoint project_id reported by server responses."""
        if not isinstance(payload, dict):
            return getattr(self, "_project_id", None)
        pid = payload.get("project_id")
        if not pid and isinstance(payload.get("checkpoint"), dict):
            pid = payload["checkpoint"].get("project_id")
        if not pid and isinstance(payload.get("results"), dict):
            pid = payload["results"].get("project_id")
        if isinstance(pid, str) and pid.strip():
            self._project_id = pid.strip()
        return getattr(self, "_project_id", None)

    def _project_headers(self, expected_project_id: Optional[str] = None) -> Optional[dict]:
        pid = expected_project_id if expected_project_id is not None else getattr(self, "_project_id", None)
        if isinstance(pid, str) and pid.strip():
            return {"X-FiberBrowser-Project-Id": pid.strip()}
        return None

    def _workspace_has_work(self) -> bool:
        """Return True if the workspace has datasets OR dataset-free work (gallery, catalog, tracks, annotations, reference).

        Fails closed (returns True) on ANY non-dict, error, or malformed response across every
        provider so unknown work status NEVER bypasses automatic safety checkpoints (R8-M10, R9-M06).
        """
        def _is_error_body(body: Any) -> bool:
            return not isinstance(body, dict) or bool(body.get("error")) or body.get("success") is False

        try:
            ds_raw = self._get("/api/datasets")
            if isinstance(ds_raw, list):
                if len(ds_raw) > 0:
                    return True
            elif isinstance(ds_raw, dict):
                if ds_raw.get("error") or ds_raw.get("success") is False:
                    return True
                ds_list = ds_raw.get("datasets")
                if not isinstance(ds_list, list):
                    return True
                if len(ds_list) > 0:
                    return True
            else:
                return True
        except Exception:
            return True
        try:
            tr = self._get("/api/tracks")
            if isinstance(tr, list):
                if len(tr) > 0:
                    return True
            elif isinstance(tr, dict):
                if tr.get("error") or tr.get("success") is False:
                    return True
                tracks = tr.get("tracks")
                if not isinstance(tracks, list):
                    return True
                if len(tracks) > 0:
                    return True
            else:
                return True
        except Exception:
            return True
        try:
            ann = self._get("/api/annotations/files")
            if isinstance(ann, list):
                if len(ann) > 0:
                    return True
            elif isinstance(ann, dict):
                if ann.get("error") or ann.get("success") is False:
                    return True
                ann_files = ann.get("files")
                if not isinstance(ann_files, list):
                    return True
                if len(ann_files) > 0:
                    return True
            else:
                return True
        except Exception:
            return True
        try:
            cm = self._get("/api/dafc/status")
            if _is_error_body(cm):
                return True
            # Fail closed on missing or non-boolean `loaded` field (R11-H12).
            if "loaded" not in cm or not isinstance(cm["loaded"], bool):
                return True
            if "cool_file" in cm and cm["cool_file"] is not None and not isinstance(cm["cool_file"], str):
                return True
            if "file" in cm and cm["file"] is not None and not isinstance(cm["file"], str):
                return True
            if cm["loaded"] or cm.get("cool_file") or cm.get("file"):
                return True
        except Exception as exc:
            resp = getattr(exc, "response", None)
            status_code = getattr(resp, "status_code", None) or getattr(exc, "code", None)
            if status_code not in (404, 405, 501):
                return True
        try:
            st = self._get("/api/status")
            if _is_error_body(st):
                return True
            # Fail closed on missing/negative/malformed consumed schema fields in /api/status (R10-M06, R11-H12).
            if "datasets" not in st and "dataset_count" not in st:
                return True
            if "datasets" in st:
                raw_ds = st["datasets"]
                if raw_ds is None or isinstance(raw_ds, bool) or not isinstance(raw_ds, (int, float, list)):
                    return True
                if isinstance(raw_ds, (int, float)) and (not math.isfinite(raw_ds) or raw_ds < 0):
                    return True
            if "dataset_count" in st and st["dataset_count"] is not None:
                raw_dc = st["dataset_count"]
                if isinstance(raw_dc, bool) or not isinstance(raw_dc, (int, float)) or not math.isfinite(raw_dc) or raw_dc < 0:
                    return True
            for bool_k in ("has_fasta", "fasta_loaded", "has_gtf", "gtf_loaded", "has_fire"):
                if bool_k in st and st[bool_k] is not None and not isinstance(st[bool_k], bool):
                    return True
            for count_k in ("gene_count", "track_count"):
                if count_k in st and st[count_k] is not None:
                    cv = st[count_k]
                    if isinstance(cv, bool) or not isinstance(cv, (int, float)) or not math.isfinite(cv) or cv < 0:
                        return True
            if "overlays" in st and st["overlays"] is not None:
                ov_v = st["overlays"]
                if isinstance(ov_v, bool) or not isinstance(ov_v, (int, float, list, dict)):
                    return True
                if isinstance(ov_v, (int, float)) and (not math.isfinite(ov_v) or ov_v < 0):
                    return True
            if "current_genome" in st and st["current_genome"] is not None and not isinstance(st["current_genome"], str):
                return True
            if "reference" in st and st["reference"] is not None and not isinstance(st["reference"], dict):
                return True
            ds_raw_val = st.get("datasets", st.get("dataset_count", 0))
            ds_count = len(ds_raw_val) if isinstance(ds_raw_val, list) else (ds_raw_val or 0)
            ov_val = st.get("overlays")
            has_overlays = (ov_val > 0) if isinstance(ov_val, (int, float)) and not isinstance(ov_val, bool) else bool(ov_val)
            ref_obj = st.get("reference") if isinstance(st.get("reference"), dict) else {}
            if (
                st.get("has_fasta")
                or st.get("fasta_loaded")
                or bool(st.get("fasta_path"))
                or bool(st.get("current_genome"))
                or bool(ref_obj.get("assembly"))
                or bool(ref_obj.get("fasta"))
                or st.get("has_gtf")
                or st.get("gtf_loaded")
                or (isinstance(st.get("gene_count"), (int, float)) and st["gene_count"] > 0)
                or (isinstance(st.get("track_count"), (int, float)) and st["track_count"] > 0)
                or has_overlays
                or bool(st.get("annotations"))
                or bool(st.get("plasmids"))
                or bool(st.get("has_fire"))
                or (isinstance(ds_count, (int, float)) and ds_count > 0)
            ):
                return True
        except Exception:
            return True
        try:
            # Must pass full=true so /api/render/live_state returns the live frontend_state object.
            live = self._get("/api/render/live_state", params={"full": "true"})
            if _is_error_body(live):
                return True
            avail = live.get("available")
            if "available" in live and not isinstance(avail, bool):
                return True
            if avail is False and "frontend_state" not in live:
                fe = None
            elif "frontend_state" not in live:
                return True
            else:
                fe = live.get("frontend_state")
            if fe is not None and not isinstance(fe, dict):
                return True
            if isinstance(fe, dict):
                # Validate consumed nested types — ANY malformed nested field fails closed (True) (R11-H12).
                for list_k in (
                    "gallery", "catalog", "savedTracks", "captureRegions", "selectedPeaks",
                    "footprintGroups", "panels", "selectedFeatures", "pinnedReadIds",
                    "savedClusters", "compositeTracks", "highlights", "cooccClusterSelections",
                    "peakRules",
                ):
                    if list_k in fe and fe[list_k] is not None and not isinstance(fe[list_k], list):
                        return True
                for dict_k in (
                    "plotsWorkspace", "plotsGallery", "featureHub",
                    "excludedReadIds", "filteredReadIds", "clusterAssignments", "readFilterSources",
                ):
                    if dict_k in fe and fe[dict_k] is not None and not isinstance(fe[dict_k], dict):
                        return True
                pw = fe.get("plotsWorkspace") or {}
                for pwk in ("items", "panels", "plots", "specs"):
                    if pwk in pw and pw[pwk] is not None and not isinstance(pw[pwk], list):
                        return True
                pw_items = pw.get("items") or pw.get("panels") or pw.get("plots") or pw.get("specs") or []
                plots_gallery = fe.get("plotsGallery") or {}
                if "entries" in plots_gallery and plots_gallery["entries"] is not None and not isinstance(plots_gallery["entries"], list):
                    return True
                if "items" in plots_gallery and plots_gallery["items"] is not None and not isinstance(plots_gallery["items"], list):
                    return True
                if "states" in plots_gallery and plots_gallery["states"] is not None and not isinstance(plots_gallery["states"], dict):
                    return True
                plots_gallery_entries = plots_gallery.get("entries") or []
                plots_gallery_items = plots_gallery.get("items") or []
                plots_gallery_states = plots_gallery.get("states") or {}
                gallery = fe.get("gallery") or []
                hub = fe.get("featureHub") or {}
                for hk in ("scans", "anchors", "selected", "assocRuns"):
                    if hk in hub and hub[hk] is not None and not isinstance(hub[hk], list):
                        return True
                if "pinned" in hub and hub["pinned"] is not None and not isinstance(hub["pinned"], (list, dict)):
                    return True
                for hk in ("overlay", "find"):
                    if hk in hub and hub[hk] is not None and not isinstance(hub[hk], dict):
                        return True
                hub_scans = hub.get("scans") or []
                hub_anchors = hub.get("anchors") or []
                hub_selected = hub.get("selected") or []
                hub_assoc = hub.get("assocRuns") or []
                hub_pinned = hub.get("pinned") or []
                hub_overlay = hub.get("overlay") if hub.get("overlay") else None
                hub_find = hub.get("find") if hub.get("find") else None
                selected_features = fe.get("selectedFeatures") or []
                pinned_reads = fe.get("pinnedReadIds") or []
                excluded_reads = fe.get("excludedReadIds") or {}
                has_excluded = any((isinstance(v, list) and len(v) > 0) or (v is not None and not isinstance(v, list)) for v in excluded_reads.values())
                filtered_reads = fe.get("filteredReadIds") or {}
                has_filtered = any((isinstance(v, list) and len(v) > 0) or (v is not None and not isinstance(v, list)) for v in filtered_reads.values())
                cluster_assigns = fe.get("clusterAssignments") or {}
                has_clusters = any((isinstance(v, dict) and len(v) > 0) or (v is not None and not isinstance(v, dict)) for v in cluster_assigns.values())
                composites = [
                    c for c in (fe.get("compositeTracks") or [])
                    if isinstance(c, dict) and c.get("id") != "__default_metaprofile__" and not c.get("isDefault")
                ]
                custom_peak_rules = [
                    r for r in (fe.get("peakRules") or [])
                    if isinstance(r, dict) and r.get("id") not in ("default-accessibility", "default-custom")
                ]
                if (
                    len(plots_gallery_entries) > 0
                    or len(plots_gallery_items) > 0
                    or len(plots_gallery_states) > 0
                    or len(gallery) > 0
                    or len(pw_items) > 0
                    or len(fe.get("catalog") or []) > 0
                    or len(fe.get("savedTracks") or []) > 0
                    or len(fe.get("captureRegions") or []) > 0
                    or len(fe.get("selectedPeaks") or []) > 0
                    or len(fe.get("footprintGroups") or []) > 0
                    or len(fe.get("savedClusters") or []) > 0
                    or len(custom_peak_rules) > 0
                    or len(fe.get("highlights") or []) > 0
                    or len(fe.get("cooccClusterSelections") or []) > 0
                    or len(fe.get("panels") or []) > 0
                    or len(fe.get("readFilterSources") or {}) > 0
                    or len(selected_features) > 0
                    or len(pinned_reads) > 0
                    or has_excluded
                    or has_filtered
                    or has_clusters
                    or len(hub_scans) > 0
                    or len(hub_anchors) > 0
                    or len(hub_selected) > 0
                    or len(hub_assoc) > 0
                    or len(hub_pinned) > 0
                    or hub_overlay is not None
                    or hub_find is not None
                    or len(composites) > 0
                ):
                    return True
        except Exception:
            return True
        return False

    def load_session(self, filepath: str, path_mapping: dict = None,
                     search_root: str = None,
                     import_checkpoints: bool = True,
                     safety_checkpoint: bool = True,
                     expected_generation: Optional[int] = None,
                     expected_project_id: Optional[str] = None) -> dict:
        """
        Import a browser session from a JSON file.

        Args:
            filepath: Path to a session JSON file
            path_mapping: Saved path → path on this computer, for files that
                moved (see :meth:`check_session_files`). Relinks the active
                session on import; historical checkpoints imported from a v3.0
                file retain their original paths and can be relinked when
                restoring via :meth:`check_checkpoint_files` and
                :meth:`restore_checkpoint`.
            search_root: Find moved files under this folder automatically.
            import_checkpoints: For v3.0 session files carrying project
                checkpoints, import them into a fresh local project (default True).
            safety_checkpoint: When True (default), captures a deduplicated automatic
                safety checkpoint of the current populated workspace (including
                dataset-free gallery/catalog/track work) before replacing it (waiting
                for settled browser state when a tab is connected). Raises
                :class:`CheckpointError` without mutating the workspace if capture
                fails (e.g. quota, active job, or conflict); skips cleanly on empty
                workspaces or when checkpoints are disabled in the current mode/policy.
                Pass ``safety_checkpoint=False`` to opt out explicitly.
            expected_generation: Optional workspace generation guard; when omitted
                and ``safety_checkpoint=True``, binds automatically to the initiating
                generation captured during safety preparation.
            expected_project_id: Optional checkpoint project binding guard; when
                omitted and ``safety_checkpoint=True``, propagates the project
                identity bound during safety preparation into the import request.

        Returns:
            dict with import results
        """
        bound_gen = expected_generation
        bound_pid = expected_project_id
        prot_token: Optional[str] = None
        backup: Optional[dict] = None
        if safety_checkpoint:
            backup = self._maybe_safety_checkpoint(
                "Before loading session",
                reason="before_session_replace",
                expected_generation=bound_gen,
                expected_project_id=bound_pid,
                wait_for_browser=True,
                timeout=30.0,
                skip_if_empty=True,
            )
            if isinstance(backup, dict):
                if bound_gen is None and backup.get("workspace_generation") is not None:
                    bound_gen = int(backup["workspace_generation"])
                if bound_pid is None:
                    b_cp = backup.get("checkpoint") if isinstance(backup.get("checkpoint"), dict) else {}
                    b_pid = b_cp.get("project_id") or backup.get("project_id")
                    if isinstance(b_pid, str) and b_pid.strip():
                        bound_pid = b_pid.strip()
                pt = backup.get("protection_token")
                if isinstance(pt, str) and pt.strip():
                    prot_token = pt.strip()
            if bound_gen is None or bound_pid is None:
                try:
                    rev = self.workspace_revision()
                    if bound_gen is None and rev.get("workspace_generation") is not None:
                        bound_gen = int(rev["workspace_generation"])
                    if bound_pid is None and isinstance(rev.get("project_id"), str) and rev["project_id"].strip():
                        bound_pid = rev["project_id"].strip()
                except Exception:
                    pass
        try:
            with open(filepath) as f:
                session = json.load(f)
            if search_root:
                checked = self.check_session_files(filepath, search_root=search_root, mapping=path_mapping)
                path_mapping = checked.get('mapping') or path_mapping
            body = {'session': session, 'import_checkpoints': bool(import_checkpoints)}
            if path_mapping:
                body['path_mapping'] = path_mapping
            if prot_token:
                body['protection_token'] = prot_token
            headers: dict[str, str] = {}
            if bound_gen is not None:
                headers["X-FiberBrowser-Workspace-Generation"] = str(int(bound_gen))
            if bound_pid:
                headers["X-FiberBrowser-Project-Id"] = str(bound_pid)
            res = self._post("/api/session/import", body, headers=headers or None)
            self._record_project_id(res)
            return res
        except BaseException:
            self._release_protection_best_effort(backup)
            raise

    def _maybe_safety_checkpoint(
        self,
        name: str,
        *,
        reason: str,
        protect_checkpoint_id: Optional[str] = None,
        expected_generation: Optional[int] = None,
        expected_project_id: Optional[str] = None,
        wait_for_browser: bool = True,
        timeout: float = 30.0,
        skip_if_empty: bool = False,
    ) -> Optional[dict]:
        if not hasattr(self, "_project_id") and getattr(self, "_session", None) is None:
            return None
        if skip_if_empty and not self._workspace_has_work():
            return None
        try:
            return self.checkpoint(
                name,
                kind="automatic",
                reason=reason,
                deduplicate=True,
                protect_checkpoint_id=protect_checkpoint_id,
                expected_generation=expected_generation,
                expected_project_id=expected_project_id,
                wait_for_browser=wait_for_browser,
                timeout=timeout,
            )
        except CheckpointError as exc:
            if exc.code in ("auto_checkpoints_disabled", "checkpoints_unavailable_in_mode"):
                return None
            raise

    # =========================================================================
    # Checkpoints (whole-experiment snapshots & transactional restore)
    # =========================================================================

    def _checkpoint_request(
        self,
        method: str,
        endpoint: str,
        *,
        data: Optional[dict] = None,
        params: Optional[dict] = None,
        timeout: int = 60,
        headers: Optional[dict] = None,
    ) -> dict:
        session = self._http_session()
        if hasattr(session, "request"):
            r = session.request(
                method,
                f"{self.url}{endpoint}",
                json=data,
                params=params,
                timeout=timeout,
                headers=headers,
            )
        else:
            fn = getattr(session, method.lower())
            call_kwargs: dict = {"params": params, "timeout": timeout}
            if headers:
                call_kwargs["headers"] = headers
            if data is not None:
                call_kwargs["json"] = data
            r = fn(f"{self.url}{endpoint}", **call_kwargs)
        if r.status_code >= 400:
            body = None
            try:
                body = r.json()
            except Exception:
                body = None
            if isinstance(body, dict):
                nested = body.get("detail") if isinstance(body.get("detail"), dict) else {}
                msg = str(
                    body.get("message")
                    or nested.get("message")
                    or (body.get("detail") if isinstance(body.get("detail"), str) else None)
                    or body.get("error")
                    or f"HTTP {r.status_code}"
                )
                code = str(
                    body.get("code")
                    or nested.get("code")
                    or body.get("error")
                    or f"http_{r.status_code}"
                )
                raise CheckpointError(
                    msg,
                    code=code,
                    status_code=r.status_code,
                    remediation=str(body.get("remediation") or nested.get("remediation") or ""),
                    details=body.get("details") if isinstance(body.get("details"), dict) else (
                        nested.get("details") if isinstance(nested.get("details"), dict) else {}
                    ),
                    body=body,
                )
            r.raise_for_status()
        return r.json()

    def checkpoint(
        self,
        name: Optional[str] = None,
        *,
        description: Optional[str] = None,
        kind: str = "manual",
        reason: Optional[str] = None,
        chrom: Optional[str] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        frontend_state: Optional[dict] = None,
        panel_read_scopes: Optional[dict] = None,
        deduplicate: bool = False,
        protect_checkpoint_id: Optional[str] = None,
        expected_generation: Optional[int] = None,
        expected_project_id: Optional[str] = None,
        require_displayed_scope: bool = False,
        wait_for_browser: bool = True,
        timeout: float = 30.0,
        window_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        """Capture an immutable named checkpoint of the current workspace experiment.

        Captures datasets, references, pop-out read pools, complete cluster fits
        (including ``cluster_element_info``) and completed refill results, workspace
        read settings, and displayed read scopes. Raises :class:`CheckpointError`
        when the workspace contains running jobs or features that cannot yet be
        restored identically.
        """
        body: Dict[str, Any] = {
            "name": name,
            "description": description,
            "kind": kind,
            "deduplicate": bool(deduplicate),
            "require_displayed_scope": bool(require_displayed_scope),
            "wait_for_browser": bool(wait_for_browser),
            "browser_timeout": float(timeout),
        }
        if reason is not None:
            body["reason"] = str(reason)
        if protect_checkpoint_id is not None:
            body["protect_checkpoint_id"] = str(protect_checkpoint_id)
        if chrom is not None:
            body["chrom"] = chrom
        if start is not None:
            body["start"] = int(start)
        if end is not None:
            body["end"] = int(end)
        if frontend_state is not None:
            body["frontend_state"] = frontend_state
        if panel_read_scopes is not None:
            body["panel_read_scopes"] = panel_read_scopes
        if expected_generation is not None:
            body["expected_generation"] = int(expected_generation)
        if window_id is not None:
            body["window_id"] = str(window_id)
        if idempotency_key is not None:
            body["idempotency_key"] = str(idempotency_key)
        res = self._checkpoint_request(
            "POST",
            "/api/checkpoints",
            data=body,
            timeout=max(60, int(timeout) + 15),
            headers=self._project_headers(expected_project_id),
        )
        self._record_project_id(res)
        record = dict(res.get("checkpoint") or {})
        record["workspace_generation"] = res.get("workspace_generation")
        record["checkpoint_revision"] = res.get("checkpoint_revision")
        if res.get("protection_token"):
            record["protection_token"] = res.get("protection_token")
        return record

    def checkpoints(self) -> list[dict]:
        """List saved checkpoints in this workspace's project (metadata only)."""
        res = self._checkpoint_request("GET", "/api/checkpoints")
        self._record_project_id(res)
        return list(res.get("checkpoints") or [])

    def get_checkpoint(self, checkpoint_id: str, *, expected_project_id: Optional[str] = None) -> dict:
        """Inspect a checkpoint's metadata, dependencies, read settings, and panel scopes."""
        res = self._checkpoint_request(
            "GET",
            f"/api/checkpoints/{checkpoint_id}",
            headers=self._project_headers(expected_project_id),
        )
        self._record_project_id(res)
        return res

    def check_checkpoint_files(
        self,
        checkpoint_id: str,
        *,
        search_root: Optional[str] = None,
        mapping: Optional[dict] = None,
        expected_project_id: Optional[str] = None,
    ) -> dict:
        """Check whether every file dependency of a checkpoint exists and matches its fingerprint."""
        body: Dict[str, Any] = {}
        if search_root is not None:
            body["search_root"] = search_root
        if mapping is not None:
            body["mapping"] = mapping
        return self._checkpoint_request(
            "POST",
            f"/api/checkpoints/{checkpoint_id}/check_files",
            data=body,
            headers=self._project_headers(expected_project_id),
        )

    def get_checkpoint_read_scope(
        self,
        checkpoint_id: str,
        panel_id: Optional[str] = None,
        *,
        expected_project_id: Optional[str] = None,
    ) -> dict:
        """Return the saved displayed-read scope(s) captured for a checkpoint."""
        params = {"panel_id": panel_id} if panel_id is not None else None
        return self._checkpoint_request(
            "GET",
            f"/api/checkpoints/{checkpoint_id}/read_scope",
            params=params,
            headers=self._project_headers(expected_project_id),
        )

    def prepare_checkpoint_restore(
        self,
        checkpoint_id: str,
        *,
        path_mapping: Optional[dict] = None,
        expected_generation: Optional[int] = None,
        expected_project_id: Optional[str] = None,
        protection_token: Optional[str] = None,
    ) -> dict:
        """Run preflight and isolated candidate staging for a checkpoint without mutating active state."""
        body: Dict[str, Any] = {}
        if path_mapping:
            body["path_mapping"] = path_mapping
        if expected_generation is not None:
            body["expected_generation"] = int(expected_generation)
        if protection_token is not None:
            body["protection_token"] = str(protection_token)
        res = self._checkpoint_request(
            "POST",
            f"/api/checkpoints/{checkpoint_id}/prepare",
            data=body,
            timeout=120,
            headers=self._project_headers(expected_project_id),
        )
        self._record_project_id(res)
        return res

    def restore_checkpoint(
        self,
        checkpoint_id: str,
        *,
        path_mapping: Optional[dict] = None,
        search_root: Optional[str] = None,
        expected_generation: Optional[int] = None,
        expected_project_id: Optional[str] = None,
        prepare_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        safety_checkpoint: bool = True,
        wait: bool = True,
        timeout: float = 60.0,
    ) -> dict:
        """Transactionally restore a checkpoint (preflight, isolated staging, atomic commit).

        When ``safety_checkpoint=True`` (default), captures a deduplicated automatic
        safety checkpoint protecting ``checkpoint_id`` from eviction before restoring
        (waiting for settled browser state when ``wait=True`` and a tab is connected),
        and carries the safety capture's workspace generation and project identity into
        the restore request. Raises :class:`CheckpointError` without mutating active
        state if safety backup fails (pass ``safety_checkpoint=False`` to opt out).
        """
        bound_gen = expected_generation
        bound_pid = expected_project_id
        prot_tok: Optional[str] = None
        safety_receipt: Optional[dict] = None
        if safety_checkpoint:
            backup = self._maybe_safety_checkpoint(
                f"Before restoring {checkpoint_id}",
                reason="before_restore",
                protect_checkpoint_id=checkpoint_id,
                expected_generation=bound_gen,
                expected_project_id=bound_pid,
                wait_for_browser=bool(wait),
                timeout=min(float(timeout), 30.0),
                skip_if_empty=False,
            )
            if isinstance(backup, dict):
                safety_receipt = backup
                if bound_gen is None and backup.get("workspace_generation") is not None:
                    bound_gen = int(backup["workspace_generation"])
                if bound_pid is None and backup.get("project_id"):
                    bound_pid = str(backup["project_id"])
                if isinstance(backup.get("protection_token"), str) and backup["protection_token"]:
                    prot_tok = backup["protection_token"]
            elif bound_gen is None or bound_pid is None:
                try:
                    rev = self.workspace_revision()
                    if bound_gen is None and rev.get("workspace_generation") is not None:
                        bound_gen = int(rev["workspace_generation"])
                    if bound_pid is None and rev.get("project_id"):
                        bound_pid = str(rev["project_id"])
                except Exception:
                    pass
        completed = False
        try:
            if search_root:
                checked = self.check_checkpoint_files(
                    checkpoint_id,
                    search_root=search_root,
                    mapping=path_mapping,
                    expected_project_id=bound_pid,
                )
                path_mapping = checked.get("mapping") or path_mapping
            body: Dict[str, Any] = {
                "wait_for_browser": bool(wait),
                "browser_timeout": float(timeout),
            }
            if path_mapping:
                body["path_mapping"] = path_mapping
            if bound_gen is not None:
                body["expected_generation"] = int(bound_gen)
            if prepare_id is not None:
                body["prepare_id"] = str(prepare_id)
            if prot_tok is not None:
                body["protection_token"] = prot_tok
            if idempotency_key is not None:
                body["idempotency_key"] = str(idempotency_key)
            res = self._checkpoint_request(
                "POST",
                f"/api/checkpoints/{checkpoint_id}/restore",
                data=body,
                timeout=max(120, int(timeout) + 30),
                headers=self._project_headers(bound_pid),
            )
            completed = True
            self._record_project_id(res)
            return res
        finally:
            if not completed and safety_receipt is not None:
                self._release_protection_best_effort(safety_receipt)

    def delete_checkpoint(self, checkpoint_id: str, *, expected_project_id: Optional[str] = None) -> dict:
        """Delete a saved checkpoint and reclaim only unreferenced deduplicated objects."""
        return self._checkpoint_request(
            "DELETE",
            f"/api/checkpoints/{checkpoint_id}",
            headers=self._project_headers(expected_project_id),
        )

    def rename_checkpoint(
        self,
        checkpoint_id: str,
        name: str,
        *,
        description: Optional[str] = None,
        expected_project_id: Optional[str] = None,
    ) -> dict:
        """Rename a checkpoint (and optionally update its description) without mutating stored objects."""
        body: Dict[str, Any] = {"name": str(name)}
        if description is not None:
            body["description"] = description
        res = self._checkpoint_request(
            "PATCH",
            f"/api/checkpoints/{checkpoint_id}",
            data=body,
            headers=self._project_headers(expected_project_id),
        )
        self._record_project_id(res)
        return res

    def pin_checkpoint(
        self,
        checkpoint_id: str,
        pinned: bool = True,
        *,
        expected_project_id: Optional[str] = None,
    ) -> dict:
        """Pin or unpin a checkpoint (pinned automatic checkpoints are never evicted by retention cleanup)."""
        res = self._checkpoint_request(
            "PATCH",
            f"/api/checkpoints/{checkpoint_id}",
            data={"pinned": bool(pinned)},
            headers=self._project_headers(expected_project_id),
        )
        self._record_project_id(res)
        return res

    def branch_checkpoint(
        self,
        checkpoint_id: str,
        name: Optional[str] = None,
        *,
        description: Optional[str] = None,
        path_mapping: Optional[dict] = None,
        expected_generation: Optional[int] = None,
        expected_project_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        safety_checkpoint: bool = True,
        wait: bool = True,
        timeout: float = 60.0,
    ) -> dict:
        """Create a named child checkpoint initialized from ``checkpoint_id`` and activate it.

        When ``safety_checkpoint=True`` (default), captures a deduplicated automatic
        safety checkpoint protecting ``checkpoint_id`` from eviction before branching
        (waiting for settled browser state when ``wait=True`` and a tab is connected),
        and carries the safety capture's workspace generation and project identity into
        the branch request. Raises :class:`CheckpointError` without mutating active
        state if safety backup fails (pass ``safety_checkpoint=False`` to opt out).
        """
        bound_gen = expected_generation
        bound_pid = expected_project_id
        prot_tok: Optional[str] = None
        safety_receipt: Optional[dict] = None
        if safety_checkpoint:
            backup = self._maybe_safety_checkpoint(
                f"Before branching {checkpoint_id}",
                reason="before_branch",
                protect_checkpoint_id=checkpoint_id,
                expected_generation=bound_gen,
                expected_project_id=bound_pid,
                wait_for_browser=bool(wait),
                timeout=min(float(timeout), 30.0),
                skip_if_empty=False,
            )
            if isinstance(backup, dict):
                safety_receipt = backup
                if bound_gen is None and backup.get("workspace_generation") is not None:
                    bound_gen = int(backup["workspace_generation"])
                if bound_pid is None and backup.get("project_id"):
                    bound_pid = str(backup["project_id"])
                if isinstance(backup.get("protection_token"), str) and backup["protection_token"]:
                    prot_tok = backup["protection_token"]
            elif bound_gen is None or bound_pid is None:
                try:
                    rev = self.workspace_revision()
                    if bound_gen is None and rev.get("workspace_generation") is not None:
                        bound_gen = int(rev["workspace_generation"])
                    if bound_pid is None and rev.get("project_id"):
                        bound_pid = str(rev["project_id"])
                except Exception:
                    pass
        completed = False
        try:
            body: Dict[str, Any] = {
                "wait_for_browser": bool(wait),
                "browser_timeout": float(timeout),
            }
            if name is not None:
                body["name"] = str(name)
            if description is not None:
                body["description"] = description
            if prot_tok is not None:
                body["protection_token"] = prot_tok
            if path_mapping:
                body["path_mapping"] = path_mapping
            if bound_gen is not None:
                body["expected_generation"] = int(bound_gen)
            if idempotency_key is not None:
                body["idempotency_key"] = str(idempotency_key)
            res = self._checkpoint_request(
                "POST",
                f"/api/checkpoints/{checkpoint_id}/branch",
                data=body,
                timeout=max(120, int(timeout) + 30),
                headers=self._project_headers(bound_pid),
            )
            completed = True
            self._record_project_id(res)
            return res
        finally:
            if not completed and safety_receipt is not None:
                self._release_protection_best_effort(safety_receipt)

    def compare_checkpoints(
        self,
        left_id: str,
        right_id: str,
        *,
        expected_project_id: Optional[str] = None,
    ) -> dict:
        """Compare two checkpoints and return a lightweight structured diff table."""
        return self._checkpoint_request(
            "GET",
            "/api/checkpoints/compare",
            params={"left": str(left_id), "right": str(right_id)},
            headers=self._project_headers(expected_project_id),
        )

    def checkpoint_settings(self) -> dict:
        """Return the current project's checkpoint retention and storage limits."""
        res = self._checkpoint_request("GET", "/api/checkpoints/settings")
        self._record_project_id(res)
        return res

    def set_checkpoint_settings(
        self,
        *,
        max_manual_checkpoints: Optional[int] = None,
        max_auto_checkpoints: Optional[int] = None,
        auto_retention_days: Optional[int] = None,
        max_project_bytes: Optional[int] = None,
        expected_project_id: Optional[str] = None,
    ) -> dict:
        """Update the current project's checkpoint retention and storage limits."""
        body: Dict[str, Any] = {}
        if max_manual_checkpoints is not None:
            body["max_manual_checkpoints"] = int(max_manual_checkpoints)
        if max_auto_checkpoints is not None:
            body["max_auto_checkpoints"] = int(max_auto_checkpoints)
        if auto_retention_days is not None:
            body["auto_retention_days"] = int(auto_retention_days)
        if max_project_bytes is not None:
            body["max_project_bytes"] = int(max_project_bytes)
        res = self._checkpoint_request(
            "PATCH",
            "/api/checkpoints/settings",
            data=body,
            headers=self._project_headers(expected_project_id),
        )
        self._record_project_id(res)
        return res

    def checkpoint_recovery(self) -> dict:
        """Inspect available durable crash-recovery state and persisted checkpoint projects on disk."""
        res = self._checkpoint_request("GET", "/api/checkpoints/recovery")
        self._record_project_id(res)
        return res

    def restore_recovery(
        self,
        *,
        project_id: Optional[str] = None,
        expected_project_id: Optional[str] = None,
        path_mapping: Optional[dict] = None,
        expected_generation: Optional[int] = None,
        expected_digest: Optional[str] = None,
        expected_updated_at: Optional[str] = None,
        require_empty_workspace: bool = False,
        auto_checkpoint: bool = True,
        wait: bool = True,
        timeout: float = 60.0,
    ) -> dict:
        """Transactionally restore the durable working-state recovery snapshot on disk.

        Saves an automatic safety checkpoint first when ``auto_checkpoint=True`` (default),
        ``require_empty_workspace`` is False, and live work is present (R9-H07).
        """
        effective_expected_gen = expected_generation
        effective_expected_pid = expected_project_id
        prot_token: Optional[str] = None
        safety_receipt: Optional[dict] = None
        if auto_checkpoint and not require_empty_workspace:
            backup = self._maybe_safety_checkpoint(
                "Before restoring recovery",
                reason="before_recovery_restore",
                expected_generation=effective_expected_gen,
                expected_project_id=effective_expected_pid,
                wait_for_browser=bool(wait),
                timeout=min(30.0, float(timeout)),
                skip_if_empty=True,
            )
            if isinstance(backup, dict):
                safety_receipt = backup
                if effective_expected_gen is None:
                    bgen = backup.get("workspace_generation")
                    if isinstance(bgen, int) and not isinstance(bgen, bool):
                        effective_expected_gen = bgen
                if effective_expected_pid is None:
                    bpid = (backup.get("checkpoint") or {}).get("project_id") or backup.get("project_id")
                    if isinstance(bpid, str) and bpid.strip():
                        effective_expected_pid = bpid.strip()
                pt = backup.get("protection_token")
                if isinstance(pt, str) and pt.strip():
                    prot_token = pt.strip()
        completed = False
        try:
            body: Dict[str, Any] = {
                "wait_for_browser": bool(wait),
                "browser_timeout": float(timeout),
                "require_empty_workspace": bool(require_empty_workspace),
            }
            if project_id is not None:
                body["project_id"] = str(project_id)
            if effective_expected_pid is not None:
                body["expected_project_id"] = str(effective_expected_pid)
            if path_mapping:
                body["path_mapping"] = path_mapping
            if effective_expected_gen is not None:
                body["expected_generation"] = int(effective_expected_gen)
            if expected_digest is not None:
                body["expected_digest"] = str(expected_digest)
            if expected_updated_at is not None:
                body["expected_updated_at"] = str(expected_updated_at)
            if prot_token is not None:
                body["protection_token"] = prot_token
            res = self._checkpoint_request(
                "POST",
                "/api/checkpoints/recovery/restore",
                data=body,
                timeout=max(120, int(timeout) + 30),
                headers=self._project_headers(effective_expected_pid) if effective_expected_pid is not None else None,
            )
            completed = True
            self._record_project_id(res)
            return res
        finally:
            if not completed and safety_receipt is not None:
                self._release_protection_best_effort(safety_receipt)

    def clear_recovery(
        self,
        *,
        project_id: Optional[str] = None,
        expected_digest: Optional[str] = None,
        expected_updated_at: Optional[str] = None,
    ) -> dict:
        """Clear the project's durable recovery snapshot while keeping all saved checkpoints intact."""
        params: Dict[str, str] = {}
        if project_id is not None:
            params["project_id"] = str(project_id)
        if expected_digest is not None:
            params["expected_digest"] = str(expected_digest)
        if expected_updated_at is not None:
            params["expected_updated_at"] = str(expected_updated_at)
        return self._checkpoint_request("DELETE", "/api/checkpoints/recovery", params=params or None)

    def checkpoint_projects(self) -> list[dict]:
        """List persisted checkpoint projects stored on disk."""
        res = self._checkpoint_request("GET", "/api/checkpoints/projects")
        return list(res.get("projects") or [])

    def open_checkpoint_project(self, project_id: str) -> dict:
        """Attach the current workspace to a persisted checkpoint project on disk."""
        res = self._checkpoint_request("POST", f"/api/checkpoints/projects/{project_id}/open")
        self._record_project_id(res)
        return res

    def workspace_revision(self) -> dict:
        """Return the current workspace generation, read-settings revision, and active checkpoint."""
        res = self._checkpoint_request("GET", "/api/workspace/revision")
        self._record_project_id(res)
        return res

    def get_status(self) -> dict:
        """Get browser status info."""
        return self._get("/api/status")

    def activity(self, *, include_background: bool = False) -> list[dict]:
        """Return currently running server-side operations from ``GET /api/activity``.

        Each entry is a dict with ``id``, ``kind``, ``label``, ``dataset``,
        ``datasets``, ``panel``, ``panels``, ``started``, ``started_ms``,
        ``elapsed_ms``, ``phase``, ``done``, ``total``, ``unit``,
        ``waiting_on_lock``, and ``background``. This call never waits on
        state or BAM locks.
        """
        params = {"include_background": "true"} if include_background else None
        payload = self._get("/api/activity", params=params)
        return list(payload.get("activities") or [])
    
    def get_clusters(self, dataset_id: str = None, fit_only: bool = False) -> Dict[str, Any]:
        """
        Get cluster assignments (if clustering was performed in browser).
        
        Args:
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
        
        Returns:
            dict with:
                - assignments: {read_id: cluster_num}
                - cluster_counts: {cluster_num: count}
                - n_reads: total reads clustered
                - n_clusters: number of clusters
                
            For combinatorial clustering, also includes:
                - n_elements: number of elements/peaks used
                - element_regions: list of {start, end} for each element
                - cluster_patterns: {cluster_id: [0,1,1,0,...]} - accessibility pattern per cluster
                - element_read_ids: {element_idx: [read_ids...]} - reads where element is accessible
                - method: 'combinatorial' or other clustering method
        """
        params = {'dataset_id': dataset_id} if dataset_id else {}
        if fit_only:
            # the fit's labels, without those a live Fill from all reads pass added
            params['fit_only'] = 'true'
        return self._get("/api/jupyter/clusters", params)

    @staticmethod
    def _tsv_cell(value: Any) -> str:
        if value is None:
            return ""
        return str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")

    @classmethod
    def _provenance_value(cls, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            text = value
        elif isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, (int, float)):
            text = str(value)
        else:
            try:
                text = json.dumps(value, separators=(",", ":"))
            except TypeError:
                text = str(value)
        return cls._tsv_cell(text)

    @classmethod
    def _format_provenance_comments(cls, provenance: Optional[Dict[str, Any]]) -> str:
        if not provenance:
            return ""
        lines = [("fiberbrowser_export", "cluster_assignments")]
        lines.extend(sorted(provenance.items(), key=lambda item: item[0]))
        return "".join(
            f"# {key}: {cls._provenance_value(value)}\n"
            for key, value in lines
        )

    @staticmethod
    def _ordered_assignment_ids(assignments: Dict[str, int], read_order: List[str] = None) -> List[str]:
        ids = list(assignments.keys())
        if not read_order:
            return ids
        rank = {rid: i for i, rid in enumerate(read_order)}
        fallback = len(rank)
        input_rank = {rid: i for i, rid in enumerate(ids)}
        return sorted(ids, key=lambda rid: (rank.get(rid, fallback), input_rank.get(rid, fallback)))

    def _normalize_read_ids_by_dataset(
        self,
        read_ids_by_dataset: Union[Dict[str, Sequence[str]], Sequence[str]],
        dataset_id: str = None,
    ) -> Dict[str, List[str]]:
        if isinstance(read_ids_by_dataset, dict):
            return {
                str(ds_id): [str(read_id) for read_id in read_ids]
                for ds_id, read_ids in read_ids_by_dataset.items()
            }
        target_dataset_id = dataset_id or self._default_dataset_id_or_legacy()
        if isinstance(read_ids_by_dataset, str):
            return {str(target_dataset_id): [read_ids_by_dataset]}
        return {str(target_dataset_id): [str(read_id) for read_id in read_ids_by_dataset]}

    @staticmethod
    def _viewer_order_map(read_ids_by_dataset: Dict[str, Sequence[str]]) -> Dict[Tuple[str, str], int]:
        order: Dict[Tuple[str, str], int] = {}
        next_order = 1
        for ds_id, read_ids in read_ids_by_dataset.items():
            for read_id in read_ids:
                key = (str(ds_id), str(read_id))
                if key in order:
                    continue
                order[key] = next_order
                next_order += 1
        return order

    def _read_stats_with_viewer_order(
        self,
        response: dict,
        read_ids_by_dataset: Dict[str, Sequence[str]],
    ) -> dict:
        """Attach browser/table-style viewer_order and sort per-read stats by it."""
        if not isinstance(response, dict):
            return response
        order = self._viewer_order_map(read_ids_by_dataset)
        fallback_order = len(order) + 1
        rows = []
        for idx, row in enumerate(response.get("per_read", []) or []):
            if not isinstance(row, dict):
                continue
            ds_id = str(row.get("dataset_id", ""))
            read_id = str(row.get("read_id", ""))
            out = dict(row)
            out["viewer_order"] = order.get((ds_id, read_id), fallback_order + idx)
            rows.append(out)
        rows.sort(key=lambda row: row.get("viewer_order", fallback_order))
        out_response = dict(response)
        out_response["per_read"] = rows
        return out_response

    def _cluster_export_provenance(
        self,
        dataset_ids: Sequence[str],
        labels: Dict[str, str],
    ) -> Dict[str, Any]:
        settings = self.get_browser_settings()
        region = self.get_region()
        active_colormap = settings.get("active_colormap") if isinstance(settings, dict) else {}
        if not isinstance(active_colormap, dict):
            active_colormap = {}

        provenance: Dict[str, Any] = {
            "dataset_ids": list(dataset_ids),
            "dataset_labels": [labels.get(ds_id, ds_id) for ds_id in dataset_ids],
        }
        for key in ("chrom", "start", "end"):
            if isinstance(region, dict) and key in region:
                provenance[key] = region.get(key)
        for key in (
            "analysis_sample_seed",
            "analysis_sample_count",
            "spanning_only",
            "peaks_locked",
            "cluster_method",
            "cluster_k",
            "small_footprint_threshold_bp",
            "accessibility_threshold",
            "selected_peak_count",
        ):
            if isinstance(settings, dict) and key in settings:
                provenance[key] = settings.get(key)
        if "qualityFilters" in active_colormap:
            provenance["quality_filters"] = active_colormap.get("qualityFilters")
        elif isinstance(settings, dict) and "quality_filters" in settings:
            provenance["quality_filters"] = settings.get("quality_filters")
        return provenance

    def get_clusters_tsv(self, dataset_ids: Union[str, Sequence[str]] = None,
                         include_patterns: bool = True,
                         include_provenance: bool = False,
                         provenance: Optional[Dict[str, Any]] = None) -> str:
        """
        Export cluster assignments as the same ordered TSV schema used by the UI.

        Rows are ordered by the browser's latest top-to-bottom read order when
        available, with unlisted reads preserving backend assignment order.

        Args:
            dataset_ids: Dataset ID or IDs. Defaults to all loaded datasets
                if available, otherwise the backend's legacy dataset alias.
            include_patterns: Include combinatorial cluster pattern column
                when pattern metadata is available.
            include_provenance: Prefix reproducibility comments from the live
                browser settings/region before the TSV header.
            provenance: Optional extra comment metadata to merge into the
                provenance block. Passing this also enables the comment block.

        Returns:
            TSV text with columns ``read_id``, ``dataset``, ``cluster``,
            optional ``pattern``, and ``viewer_order``.
        """
        if dataset_ids is None:
            datasets = self.get_datasets()
            dataset_ids_list = [d.get("id") for d in datasets if d.get("id")] or [LEGACY_PRIMARY_DATASET_ID]
        elif isinstance(dataset_ids, str):
            dataset_ids_list = [dataset_ids]
            datasets = self.get_datasets()
        else:
            dataset_ids_list = [str(d) for d in dataset_ids]
            datasets = self.get_datasets()

        labels = {d.get("id"): d.get("label") or d.get("id") for d in datasets}
        cluster_payloads = []
        has_patterns = False
        for ds_id in dataset_ids_list:
            # The fit's labels, as the browser's cluster TSV (a live refill's are a display projection; 3.1.4 merge
            # Codex #10).
            clusters = self.get_clusters(ds_id, fit_only=True)
            assignments = clusters.get("assignments") or {}
            patterns = clusters.get("cluster_patterns") or {}
            if include_patterns and patterns:
                has_patterns = True
            cluster_payloads.append((ds_id, assignments, patterns))

        header = ["read_id", "dataset", "cluster"]
        if has_patterns:
            header.append("pattern")
        header.append("viewer_order")

        lines = ["\t".join(header)]
        viewer_order = 1
        for ds_id, assignments, patterns in cluster_payloads:
            read_order = self.get_browser_read_order(ds_id)
            for read_id in self._ordered_assignment_ids(assignments, read_order):
                cluster = assignments[read_id]
                row = [read_id, labels.get(ds_id, ds_id), cluster]
                if has_patterns:
                    pattern = patterns.get(str(cluster), patterns.get(cluster))
                    row.append("".join(str(x) for x in pattern) if pattern is not None else "")
                row.append(viewer_order)
                lines.append("\t".join(self._tsv_cell(v) for v in row))
                viewer_order += 1

        prefix = ""
        if include_provenance or provenance is not None:
            merged_provenance = (
                self._cluster_export_provenance(dataset_ids_list, labels)
                if include_provenance else {}
            )
            if provenance:
                merged_provenance.update(provenance)
            prefix = self._format_provenance_comments(merged_provenance)
        return prefix + "\n".join(lines) + "\n"

    def save_clusters_tsv(self, filepath: str, dataset_ids: Union[str, Sequence[str]] = None,
                          include_patterns: bool = True,
                          include_provenance: bool = False,
                          provenance: Optional[Dict[str, Any]] = None) -> str:
        """Write ``get_clusters_tsv()`` output to ``filepath`` and return the path."""
        text = self.get_clusters_tsv(
            dataset_ids=dataset_ids,
            include_patterns=include_patterns,
            include_provenance=include_provenance,
            provenance=provenance,
        )
        with open(filepath, "w", encoding="utf-8") as handle:
            handle.write(text)
        return filepath

    # Backward-readable alias with the UI wording.
    def save_cluster_assignments_tsv(self, filepath: str, dataset_ids: Union[str, Sequence[str]] = None,
                                     include_patterns: bool = True,
                                     include_provenance: bool = False,
                                     provenance: Optional[Dict[str, Any]] = None) -> str:
        """Alias for ``save_clusters_tsv``."""
        return self.save_clusters_tsv(
            filepath,
            dataset_ids=dataset_ids,
            include_patterns=include_patterns,
            include_provenance=include_provenance,
            provenance=provenance,
        )
    
    def get_element_info(self, dataset_id: str = None) -> Dict[str, Any]:
        """
        Get element/peak information from combinatorial clustering.
        
        Args:
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
        
        Returns:
            dict with:
                - n_elements: number of elements
                - element_regions: list of {start, end} for each element
                - cluster_patterns: {cluster_id: [0,1,1,0,...]}
                - element_read_ids: {element_idx: [read_ids...]}
            
            Returns empty dict if no combinatorial clustering was performed.
        """
        clusters = self.get_clusters(dataset_id)
        
        if clusters.get('method') != 'combinatorial':
            return {}
        
        return {
            'n_elements': clusters.get('n_elements', 0),
            'element_regions': clusters.get('element_regions', []),
            'cluster_patterns': clusters.get('cluster_patterns', {}),
            'element_read_ids': clusters.get('element_read_ids', {})
        }
    
    def decode_cluster(self, cluster_id: int, dataset_id: str = None) -> Dict[str, bool]:
        """
        Decode a cluster ID to show which elements are accessible.
        
        Args:
            cluster_id: The cluster number to decode
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
        
        Returns:
            dict mapping element names (E1, E2, ...) to accessibility (True/False)
            
        Example:
            >>> client.decode_cluster(5)
            {'E1': True, 'E2': False, 'E3': True}  # cluster 5 = binary 101
        """
        clusters = self.get_clusters(dataset_id)
        patterns = clusters.get('cluster_patterns', {})
        n_elements = clusters.get('n_elements', 0)
        
        # Get pattern for this cluster
        pattern = patterns.get(str(cluster_id)) or patterns.get(cluster_id)
        
        if pattern is None:
            # Fallback: decode from binary if patterns not available
            cluster_id = int(cluster_id)
            if n_elements == 0:
                n_elements = cluster_id.bit_length() or 1
            return {
                f'E{i+1}': bool(cluster_id & (1 << (n_elements - 1 - i)))
                for i in range(n_elements)
            }
        
        return {f'E{i+1}': bool(b) for i, b in enumerate(pattern)}
    
    def get_reads_for_element(self, element_idx: int, dataset_id: str = None) -> List[str]:
        """
        Get read IDs where a specific element is accessible.
        
        Args:
            element_idx: Element index (0-based) or element number (1-based if prefixed with 'E')
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
        
        Returns:
            List of read IDs where this element is accessible
        """
        clusters = self.get_clusters(dataset_id)
        element_read_ids = clusters.get('element_read_ids', {})
        
        # Handle both int index and string like 'E1'
        if isinstance(element_idx, str) and element_idx.startswith('E'):
            element_idx = int(element_idx[1:]) - 1
        
        return element_read_ids.get(str(element_idx)) or element_read_ids.get(element_idx, [])
    
    def get_reads_with_clusters(self, dataset_id: str = None, spanning: Optional[bool] = None) -> pd.DataFrame:
        """
        Get reads with cluster assignments merged in.
        
        Args:
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
            spanning: Only return reads that span the entire region (default: the client's read policy, else off)
        
        Returns:
            DataFrame with reads and 'cluster' column
        """
        reads_df = self.get_reads(dataset_id, spanning=spanning)
        clusters = self.get_clusters(dataset_id)
        
        if clusters.get('assignments'):
            reads_df['cluster'] = reads_df['id'].map(clusters['assignments'])
        else:
            reads_df['cluster'] = None
        
        return reads_df
    
    def filter_reads(self, read_ids: List[str], dataset_id: str = None):
        """
        Filter browser view to show only specified reads.
        
        Args:
            read_ids: List of read IDs to show (all others hidden)
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
        """
        return self._post("/api/jupyter/filter", {
            'read_ids': list(read_ids),
            'dataset_id': dataset_id
        })

    def set_read_filter(self, read_ids: List[str], dataset_id: str = None):
        """Explicit alias for ``filter_reads`` used by notebook workflows."""
        return self.filter_reads(read_ids, dataset_id=dataset_id)

    def get_read_filter(self, dataset_id: str = None) -> List[str]:
        """Get the active Jupyter-controlled read filter for a dataset."""
        params = {'dataset_id': dataset_id} if dataset_id else {}
        result = self._get("/api/jupyter/filter", params)
        return result.get('read_ids', [])
    
    def clear_filter(self, dataset_id: str = None):
        """Clear read filter, show all reads."""
        params = {'dataset_id': dataset_id} if dataset_id else None
        return self._delete("/api/jupyter/filter", params=params)

    def clear_read_filter(self, dataset_id: str = None):
        """Explicit alias for ``clear_filter``."""
        return self.clear_filter(dataset_id=dataset_id)
    
    def push_reads(self, matrix: np.ndarray = None, index_df: pd.DataFrame = None, 
                   reads_df: pd.DataFrame = None, label: str = "Jupyter") -> dict:
        """
        Push custom reads to display in browser.
        
        Can provide either:
        - matrix + index_df (from to_matrix)
        - reads_df with 'id' and 'intervals' columns
        
        Args:
            matrix: Position matrix from to_matrix()
            index_df: Index DataFrame from to_matrix()
            reads_df: Alternative - DataFrame with intervals already
            label: Label for the dataset in browser
        
        Returns:
            dict with 'dataset_id' of the created dataset
        
        Example:
            # Filter matrix and push back
            mask = matrix[:, 1150] < 150
            result = client.push_reads(matrix[mask], index_df[mask], label="Filtered")
        """
        if reads_df is not None:
            df = reads_df
        elif matrix is not None and index_df is not None:
            df = self.from_matrix(matrix, index_df)
        else:
            raise ValueError("Provide either reads_df or both matrix and index_df")
        
        # Convert to list of dicts for API
        reads = []
        for _, row in df.iterrows():
            read = {'id': row['id'], 'intervals': row['intervals']}
            # Include other metadata if present
            for col in ['n_footprints', 'footprint_bases', 'chrom', 'region_start', 'region_end']:
                if col in row:
                    read[col] = row[col]
            reads.append(read)
        
        return self._post("/api/jupyter/push_reads", {
            'reads': reads,
            'label': label
        })
    
    def clear_pushed_reads(self):
        """Clear all pushed custom reads."""
        return self._delete("/api/jupyter/push_reads")

    def get_custom_reads(self, dataset_id: str) -> List[Dict[str, Any]]:
        """
        Get reads previously pushed from Python/Jupyter for a custom dataset.

        Args:
            dataset_id: ID returned by ``push_reads()``

        Returns:
            List of compact read dictionaries stored in the browser bridge
        """
        result = self._get(f"/api/jupyter/custom_reads/{dataset_id}")
        return result.get('reads', [])
    
    # =========================================================================
    # Matrix Conversion Methods
    # =========================================================================
    
    @staticmethod
    def to_matrix(reads_df: pd.DataFrame, region_width: int = None) -> Tuple[np.ndarray, pd.DataFrame]:
        """
        Convert interval-based reads DataFrame to position matrix.
        
        Args:
            reads_df: DataFrame from get_reads() with 'id' and 'intervals' columns
            region_width: Width of region (auto-detected if None)
        
        Returns:
            Tuple of:
                - matrix: np.ndarray of shape (n_reads, region_width) where values are:
                    - positive: footprint size
                    - negative: gap size  
                    - 0: no coverage
                - index_df: DataFrame with read metadata (id, n_footprints, etc.)
                           Use this to map back from matrix rows to read info
        
        Example:
            matrix, index_df = client.to_matrix(reads_df)
            # Analyze matrix...
            # Get info for row 5:
            read_info = index_df.iloc[5]
        """
        np = _ensure_numpy()
        
        if reads_df.empty:
            return np.array([]).reshape(0, 0), reads_df
        
        # Auto-detect region width from intervals
        if region_width is None:
            max_end = 0
            for intervals in reads_df['intervals']:
                for iv in intervals:
                    max_end = max(max_end, iv[1])
            region_width = max_end
        
        n_reads = len(reads_df)
        matrix = np.zeros((n_reads, region_width), dtype=np.int32)
        
        for i, row in enumerate(reads_df.itertuples()):
            for start, end, size in row.intervals:
                start = max(0, int(start))
                end = min(region_width, int(end))
                if end > start:
                    matrix[i, start:end] = int(size)
        
        # Create index DataFrame (drop intervals column for cleaner output)
        index_df = reads_df.drop(columns=['intervals']).reset_index(drop=True)
        
        return matrix, index_df
    
    @staticmethod
    def from_matrix(matrix: np.ndarray, index_df: pd.DataFrame = None) -> pd.DataFrame:
        """
        Convert position matrix back to interval-based DataFrame.
        
        Args:
            matrix: np.ndarray of shape (n_reads, region_width)
            index_df: Optional DataFrame with read metadata to merge back
        
        Returns:
            DataFrame with 'intervals' column (and merged metadata if index_df provided)
        
        Example:
            # Reorder matrix rows
            new_order = [5, 3, 1, 0, 2, 4]
            reordered_matrix = matrix[new_order]
            reordered_index = index_df.iloc[new_order].reset_index(drop=True)
            
            # Convert back
            new_df = client.from_matrix(reordered_matrix, reordered_index)
        """
        pd = _ensure_pandas()
        
        reads_data = []
        
        for i in range(matrix.shape[0]):
            row = matrix[i]
            intervals = []
            
            # Find runs of same value
            if len(row) == 0:
                reads_data.append({'intervals': []})
                continue
            
            start = 0
            current_val = row[0]
            
            for j in range(1, len(row)):
                if row[j] != current_val:
                    if current_val != 0:
                        intervals.append([start, j, int(current_val)])
                    start = j
                    current_val = row[j]
            
            # Handle last run
            if current_val != 0:
                intervals.append([start, len(row), int(current_val)])
            
            reads_data.append({'intervals': intervals})
        
        result_df = pd.DataFrame(reads_data)
        
        # Merge with index_df if provided
        if index_df is not None:
            for col in index_df.columns:
                if col != 'intervals':
                    result_df[col] = index_df[col].values
        
        return result_df
    
    @staticmethod 
    def reorder_reads(reads_df: pd.DataFrame, new_order: List[int]) -> pd.DataFrame:
        """
        Reorder reads DataFrame by row indices.
        
        Args:
            reads_df: Original DataFrame
            new_order: List of row indices in desired order
        
        Returns:
            Reordered DataFrame
        """
        return reads_df.iloc[new_order].reset_index(drop=True)
    
    # =========================================================================
    # Navigation Methods  
    # =========================================================================
    
    def goto(self, chrom: str, start: int, end: int):
        """
        Navigate the browser to a specific region.
        
        Args:
            chrom: Chromosome name
            start: Start position
            end: End position
        """
        return self._post("/api/jupyter/goto", {
            'chrom': chrom,
            'start': int(start),
            'end': int(end)
        })
    
    def goto_gene(self, gene_name: str, padding: int = 2000):
        """
        Navigate to a gene by name.
        
        Args:
            gene_name: Gene name to search for
            padding: Base pairs to add around gene (default: 2000)
        """
        return self._post("/api/jupyter/goto_gene", {
            'gene': gene_name,
            'padding': int(padding)
        })

    def queue_browser_actions(self, actions: List[dict], label: str = "Python") -> dict:
        """
        Queue UI-equivalent actions for the active browser frontend to execute.

        These actions mimic browser button/workflow behavior and are applied by
        the live browser during its normal Jupyter polling loop. Use this for
        operations that must update frontend state, not just compute backend
        results.
        """
        return self._post("/api/jupyter/actions", {
            "actions": actions,
            "label": label,
        })

    def cluster_by_saved_footprints_in_browser(self, label: str = "Python") -> dict:
        """Ask the live browser to cluster reads by which saved footprints they carry.

        Same as Binding > Co-occupancy > "Cluster reads by these footprints":
        one cluster per membership pattern (e.g. +A +B, +A -B, neither).
        """
        return self.queue_browser_actions([
            {"type": "cluster_by_saved_footprints"},
        ], label=label)

    def cluster_by_footprints(self, groups: Sequence[dict] = None, chrom: str = None,
                              start: int = None, end: int = None,
                              dataset_ids: Sequence[str] = None) -> dict:
        """Cluster reads by which footprint definitions they carry, without the browser.

        ``groups`` are saved footprint definitions (default: the browser's
        enabled saved entries, ``get_footprint_rules()``). Only reads evaluated
        for every definition are assigned. Returns
        ``{"assignments": {dataset: {read: cluster}}, "legend": [{id, pattern, label, count}]}``,
        most common pattern first.
        """
        groups = [g for g in (self.get_footprint_rules() if groups is None else groups) if g.get("enabled", True)]
        if not groups:
            raise ValueError("No footprint definitions to cluster by")
        result = self.analyze_footprints(
            chrom=chrom, start=start, end=end, dataset_ids=list(dataset_ids) if dataset_ids else None,
            footprints=[], groups=groups, include_read_analysis=True, auto_motifs=False,
            include_sequences=False, include_motifs=False, include_overlap=False,
            include_profiles=False, include_vplot=False, include_coocc=True,
        )
        counts: Dict[str, int] = {}
        patterns: Dict[str, Dict[str, str]] = {}
        for dataset_id, occupancy in (result.get("co_occupancy") or {}).items():
            per_group = occupancy.get("per_group") or []
            if len(per_group) != len(groups):
                continue
            with_sets = [set(g.get("ids_with") or []) for g in per_group]
            eligible = [set(g.get("ids_with") or []) | set(g.get("ids_without") or []) for g in per_group]
            reads = set.intersection(*eligible) if eligible else set()
            patterns[dataset_id] = {}
            for read_id in reads:
                pattern = "".join("1" if read_id in s_ else "0" for s_ in with_sets)
                patterns[dataset_id][read_id] = pattern
                counts[pattern] = counts.get(pattern, 0) + 1
        ordered = sorted(counts, key=lambda p: -counts[p])
        ids = {pattern: index for index, pattern in enumerate(ordered)}
        names = [str(g.get("name") or f"fp{i + 1}") for i, g in enumerate(groups)]
        return {
            "assignments": {ds: {r: ids[p] for r, p in by_read.items()} for ds, by_read in patterns.items()},
            "legend": [{"id": ids[p], "pattern": p, "count": counts[p],
                        "label": "  ".join(("+" if bit == "1" else "-") + names[i] for i, bit in enumerate(p))}
                       for p in ordered],
        }

    def cluster_selected_peaks_in_browser(self, label: str = "Python") -> dict:
        """Ask the live browser to run its normal Cluster button workflow."""
        return self.queue_browser_actions([
            {"type": "cluster_selected_peaks"},
        ], label=label)

    def cluster_peak_at_gene_tss_in_browser(
        self,
        gene_name: str,
        padding: int = 5000,
        tolerance_bp: int = 500,
        label: str = "Python",
    ) -> dict:
        """Ask the live browser to cluster on the peak overlapping a gene TSS."""
        return self.queue_browser_actions([
            {
                "type": "cluster_peak_at_gene_tss",
                "gene": gene_name,
                "padding_bp": int(padding),
                "tolerance_bp": int(tolerance_bp),
            }
        ], label=label)

    def get_performance_mode(self) -> dict:
        """Return the active performance mode preset, effective budgets, and custom settings."""
        return self._get("/api/app/performance")

    def set_performance_mode(
        self,
        mode: str = "auto",
        *,
        browser_tier: Optional[str] = None,
        custom: Optional[dict] = None,
        persist: bool = True,
    ) -> dict:
        """Switch the server performance mode ('auto', 'low', 'standard', 'high', or 'custom')."""
        body: dict = {"mode": mode, "persist": bool(persist)}
        if browser_tier is not None:
            body["browser_tier"] = browser_tier
        if custom is not None:
            body["custom"] = dict(custom)
        return self._post("/api/app/performance", body)

    def release_caches(self) -> dict:
        """Release read/profile caches on the running server to free memory immediately."""
        return self._post("/api/app/performance/release_caches", {})

    # =========================================================================
    # Copilot / Natural Language Methods
    # =========================================================================

    def get_copilot_capabilities(self) -> dict:
        """Return Copilot-safe API routes, backend status, and model metadata."""
        return self._get("/api/nl/capabilities")

    def plan_natural_language_command(self, text: str, context: dict = None,
                                      model: str = None,
                                      mode: str = None,
                                      previous_turns: Sequence[dict] = None) -> dict:
        """Plan a browser workflow from natural language without executing it.

        ``mode``: ``"teach"`` (default — guided walkthroughs) or ``"act"``
        (validated executable browser actions).
        """
        body = {
            "text": text,
            "context": context,
            "model": model,
            "previous_turns": list(previous_turns) if previous_turns is not None else None,
        }
        if mode is not None:
            body["mode"] = mode
        return self._post("/api/nl/plan", body)

    def plan_copilot_command(self, *args, **kwargs) -> dict:
        """Alias for ``plan_natural_language_command``."""
        return self.plan_natural_language_command(*args, **kwargs)

    def stream_natural_language_command(self, text: str, context: dict = None,
                                        model: str = None,
                                        mode: str = None,
                                        previous_turns: Sequence[dict] = None,
                                        timeout: int = 120):
        """Yield NDJSON Copilot planning events from ``/api/nl/stream``."""
        body = {
            "text": text,
            "context": context,
            "model": model,
            "previous_turns": list(previous_turns) if previous_turns is not None else None,
        }
        if mode is not None:
            body["mode"] = mode
        response = self._http_session().post(
            f"{self.url}/api/nl/stream",
            json=body,
            stream=True,
            timeout=timeout,
        )
        response.raise_for_status()
        for line in response.iter_lines(decode_unicode=True):
            if not line:
                continue
            yield json.loads(line)

    def stream_copilot_command(self, *args, **kwargs):
        """Alias for ``stream_natural_language_command``."""
        return self.stream_natural_language_command(*args, **kwargs)

    def get_copilot_agent_tools(self) -> dict:
        """Return the tool schema used by the experimental Copilot agent loop."""
        return self._get("/api/nl/agent_tools")

    def copilot_agent_step(self, messages: Sequence[dict] = None, text: str = None,
                           context: dict = None, model: str = None,
                           previous_turns: Sequence[dict] = None) -> dict:
        """Run one backend Copilot agent iteration."""
        return self._post("/api/nl/agent_step", {
            "messages": list(messages or []),
            "text": text,
            "context": context,
            "model": model,
            "previous_turns": list(previous_turns) if previous_turns is not None else None,
        })

    def setup_copilot(self, model_id: str = None) -> dict:
        """Install/start the configured local Copilot model backend."""
        return self._post("/api/nl/setup", {"model_id": model_id})

    def probe_copilot_backends(self) -> dict:
        """Report whether MLX and Ollama Copilot backends are reachable."""
        return self._get("/api/nl/probe_backends")

    def set_copilot_backend(self, backend: str) -> dict:
        """Switch the active Copilot backend to ``'mlx'`` or ``'ollama'``."""
        return self._post("/api/nl/set_backend", {"backend": backend})

    def log_copilot_session(self, session_id: str = None,
                            started_at: float = None,
                            snapshots: Sequence[dict] = None,
                            command_history: Sequence[dict] = None,
                            activity_log: Sequence[dict] = None,
                            metadata: dict = None,
                            share: bool = False,
                            share_full_details: bool = False) -> dict:
        """Persist a browser session log for Copilot evaluation/training."""
        return self._post("/api/nl/log_session", {
            "session_id": session_id,
            "started_at": started_at,
            "snapshots": list(snapshots or []),
            "command_history": list(command_history or []),
            "activity_log": list(activity_log or []),
            "metadata": metadata or {},
            "share": bool(share),
            "share_full_details": bool(share_full_details),
            "explicit": True,
        })

    def get_copilot_share_status(self) -> dict:
        """Return local shared-usage file status."""
        return self._get("/api/nl/share_status")

    def clear_copilot_shared_usage(self) -> dict:
        """Clear the local shared-usage file."""
        return self._post("/api/nl/share_clear")

    def reveal_copilot_shared_usage(self) -> dict:
        """Open the local shared-usage file/folder from the backend process."""
        return self._post("/api/nl/share_reveal")

    def get_copilot_share_upload_status(self) -> dict:
        """Return whether a usage upload receiver is configured."""
        return self._get("/api/nl/share_upload_status")

    def send_copilot_shared_usage(self) -> dict:
        """Upload the local shared-usage file to the configured receiver."""
        return self._post("/api/nl/share_send")

    # =========================================================================
    # Highlight/Overlay Methods
    # =========================================================================
    
    def highlight_reads(self, read_ids: List[str], color: str = '#ff0000', 
                        label: str = None, dataset_id: str = None):
        """
        Highlight specific reads with a color.
        
        Args:
            read_ids: List of read IDs to highlight
            color: CSS color string (default: red)
            label: Label for this highlight group
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
        
        Returns:
            dict with 'highlight_id' that can be used to remove this highlight
        
        Example:
            result = client.highlight_reads(['read1', 'read2'], color='blue', label='Cluster A')
            # Later: client.remove_highlight(result['highlight_id'])
        """
        return self._post("/api/jupyter/highlights", {
            'type': 'read',
            'read_ids': list(read_ids),
            'color': color,
            'label': label or f"Highlight ({len(read_ids)} reads)",
            'dataset_id': dataset_id
        })
    
    def highlight_footprints(self, footprints: List[Dict], color: str = '#ff0000',
                             label: str = None, dataset_id: str = None):
        """
        Highlight specific footprints.
        
        Args:
            footprints: List of {read_id, start, end} or {read_id, footprint_idx} dicts
            color: CSS color string
            label: Label for this highlight group
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
        
        Example:
            client.highlight_footprints([
                {'read_id': 'read1', 'start': 1000, 'end': 1150},
                {'read_id': 'read2', 'footprint_idx': 3}
            ], color='green')
        """
        return self._post("/api/jupyter/highlights", {
            'type': 'footprint',
            'footprints': footprints,
            'color': color,
            'label': label or f"Highlight ({len(footprints)} footprints)",
            'dataset_id': dataset_id
        })
    
    def get_highlights(self) -> List[Dict]:
        """Get all current highlights."""
        result = self._get("/api/jupyter/highlights")
        return result.get('highlights', [])
    
    def remove_highlight(self, highlight_id: str):
        """Remove a specific highlight by ID."""
        return self._delete(f"/api/jupyter/highlights/{highlight_id}")
    
    def clear_highlights(self, group: str = None):
        """
        Clear read highlights.
        
        Args:
            group: Not used (kept for API compatibility). Clears all highlights.
        """
        return self._delete("/api/jupyter/highlights")
    
    def color_footprints(self, footprint_colors: Dict[str, List[Dict]], group: str = 'default'):
        """
        Color specific footprints on specific reads.
        
        Args:
            footprint_colors: Dict mapping read_id -> list of {start, end, color}
            group: Group name for managing multiple colorings
        
        Example:
            client.color_footprints({
                'read1': [
                    {'start': 1000, 'end': 1100, 'color': 'red'},
                    {'start': 1500, 'end': 1600, 'color': 'blue'}
                ],
                'read2': [
                    {'start': 2000, 'end': 2200, 'color': 'green'}
                ]
            })
        """
        return self._post("/api/jupyter/footprint_colors", {
            'footprint_colors': footprint_colors,
            'group': group
        })

    def get_footprint_colors(self) -> List[Dict]:
        """Get all current Jupyter-controlled footprint color groups."""
        result = self._get("/api/jupyter/footprint_colors")
        return result.get('footprint_colors', [])

    def remove_footprint_colors(self, color_id: str):
        """Remove a specific footprint color group by ID."""
        return self._delete(f"/api/jupyter/footprint_colors/{color_id}")

    def remove_footprint_color(self, color_id: str):
        """Alias for ``remove_footprint_colors``."""
        return self.remove_footprint_colors(color_id)
    
    def clear_footprint_colors(self, group: str = None):
        """Clear footprint colorings."""
        params = {'group': group} if group else None
        return self._delete("/api/jupyter/footprint_colors", params=params)
    
    def add_markers(self, positions: List[Dict], group: str = 'default'):
        """
        Add position markers (vertical lines) to the view.
        
        Args:
            positions: List of {position, color, label} dicts
            group: Group name
        
        Example:
            client.add_markers([
                {'position': 5000, 'color': 'red', 'label': 'TSS'},
                {'position': 6000, 'color': 'blue', 'label': 'Peak'}
            ])
        """
        return self._post("/api/jupyter/markers", {
            'markers': positions,
            'group': group
        })

    def get_markers(self) -> List[Dict]:
        """Get all current Jupyter-controlled marker groups."""
        result = self._get("/api/jupyter/markers")
        return result.get('markers', [])

    def remove_marker(self, marker_id: str):
        """Remove a specific marker group by ID."""
        return self._delete(f"/api/jupyter/markers/{marker_id}")
    
    def clear_markers(self, group: str = None):
        """Clear position markers."""
        params = {'group': group} if group else None
        return self._delete("/api/jupyter/markers", params=params)
    
    # =========================================================================
    # Read Ordering Methods
    # =========================================================================
    
    def set_read_order(self, read_ids: List[str], dataset_id: str = None):
        """
        Set custom read ordering. Reads in the list appear first (in order),
        followed by any remaining reads.
        
        Args:
            read_ids: Ordered list of read IDs
            dataset_id: Dataset to apply ordering to (default: browser's first/current dataset)
        """
        return self._post("/api/jupyter/order", {
            'read_ids': list(read_ids),
            'dataset_id': dataset_id
        })
    
    def get_read_order(self, dataset_id: str = None) -> List[str]:
        """Get current custom read ordering."""
        params = {'dataset_id': dataset_id} if dataset_id else {}
        result = self._get("/api/jupyter/order", params)
        return result.get('read_ids', [])

    def get_browser_read_order(self, dataset_id: str = None) -> List[str]:
        """
        Get the latest top-to-bottom read order reported by the browser.

        This is browser state for reproducibility/export, not the custom order
        set by set_read_order().
        """
        params = {'dataset_id': dataset_id} if dataset_id else {}
        result = self._get("/api/jupyter/browser_order", params)
        return result.get('read_ids', [])

    def get_browser_order(self, dataset_id: str = None) -> List[str]:
        """Alias for ``get_browser_read_order``."""
        return self.get_browser_read_order(dataset_id)
    
    def clear_read_order(self, dataset_id: str = None):
        """Reset to default read ordering."""
        params = {'dataset_id': dataset_id} if dataset_id else None
        return self._delete("/api/jupyter/order", params=params)
    
    # =========================================================================
    # Utility Methods
    # =========================================================================
    
    def clear_all(self):
        """Clear all Jupyter-controlled state (highlights, ordering, markers, etc.)."""
        return self._delete("/api/jupyter/clear")

    def refresh(self):
        """Force browser to refresh the current view."""
        return self._post("/api/jupyter/refresh", {})

    def set_reproducibility(self, seed: str = None, analysis_cap: int = None,
                            display_cap: int = None, spanning: bool = None,
                            display_mode: str = None,
                            all_reads_display_cap: int = None,
                            background_read_cap: int = None,
                            profile_read_cap: int = None) -> dict:
        """
        Push global browser reproducibility/display controls from a notebook.

        Args:
            seed: Shared sampling/KMeans seed shown in Settings → Performance.
            analysis_cap: Optional analysis read cap. Use 0 to turn off.
            display_cap: Optional representative sample cap. Use 0 for the
                browser default one-read-per-pixel sampling.
            spanning: Optional global Span toggle value.
            display_mode: ``sample`` for representative display sampling, or
                ``all`` for scrollable all-row display up to the safety cap.
            all_reads_display_cap: Display row cap used by ``display_mode='all'``.
            background_read_cap: Backward-compatible name for
                ``profile_read_cap``.
            profile_read_cap: Optional browser-side profile/metaprofile pool
                cap. Use 0 to turn the cap off.
        """
        data = {}
        if seed is not None:
            data["analysis_sample_seed"] = str(seed)
        if analysis_cap is not None:
            cap = int(analysis_cap)
            data["analysis_sample_count"] = cap if cap > 0 else None
        if display_cap is not None:
            cap = int(display_cap)
            data["display_sample_count"] = cap if cap > 0 else None
        if display_mode is not None:
            data["read_display_mode"] = str(display_mode)
        if all_reads_display_cap is not None:
            data["all_reads_display_cap"] = int(all_reads_display_cap)
        if profile_read_cap is not None:
            background_read_cap = profile_read_cap
        if background_read_cap is not None:
            cap = int(background_read_cap)
            data["background_read_cap"] = cap if cap > 0 else None
        if spanning is not None:
            data["spanning_only"] = bool(spanning)
        return self._post("/api/jupyter/settings", data)

    def set_cluster_settings(self, method: str = None, k: int = None,
                             small_footprint_threshold_bp: int = None,
                             accessibility_threshold: float = None,
                             subnucleosomal_threshold: int = None,
                             cluster_order_scope: str = None, *,
                             cluster_refill: bool = None,
                             cluster_refill_max_distance: float = None) -> dict:
        """
        Push browser clustering controls from a notebook.

        Args:
            method: Cluster method shown in the browser, e.g. ``kmeans``.
            k: K value for methods that use a fixed cluster count.
            small_footprint_threshold_bp: Footprints below this size are treated
                as accessible by size-based clustering features.
            accessibility_threshold: Fraction of a peak that must be accessible
                to call that read/peak open.
            subnucleosomal_threshold: Backward-readable alias for
                ``small_footprint_threshold_bp``.
            cluster_order_scope: ``"shared"`` (the browser's default): every
                open panel draws its clusters in one shared order, so sorting,
                dragging or re-clustering in one panel reorders them in all;
                ``"per-panel"``: each panel keeps its own order.
            cluster_refill: Clusters panel "Fill from all reads" (default on): while clusters are hidden, every read
                in view is assigned to the stored clusters so the display fills with the visible clusters' reads.
            cluster_refill_max_distance: its distance cutoff, 0-1 (default 0.5; 1 keeps every read): see
                ``refill_cluster_assignments``.
        """
        data = {}
        if cluster_order_scope is not None:
            scope = {'per_panel': 'per-panel'}.get(str(cluster_order_scope), str(cluster_order_scope))
            if scope not in ('shared', 'per-panel'):
                raise ValueError("cluster_order_scope must be 'shared' or 'per-panel'")
            data["cluster_order_scope"] = scope
        if cluster_refill is not None:
            data["cluster_refill"] = bool(cluster_refill)
        if cluster_refill_max_distance is not None:
            value = float(cluster_refill_max_distance)
            if not 0 <= value <= 1:
                raise ValueError("cluster_refill_max_distance must be between 0 and 1")
            data["cluster_refill_max_distance"] = value
        if method is not None:
            data["cluster_method"] = str(method)
        if k is not None:
            data["cluster_k"] = int(k)
        if small_footprint_threshold_bp is None and subnucleosomal_threshold is not None:
            small_footprint_threshold_bp = subnucleosomal_threshold
        if small_footprint_threshold_bp is not None:
            data["small_footprint_threshold_bp"] = int(small_footprint_threshold_bp)
        if accessibility_threshold is not None:
            data["accessibility_threshold"] = float(accessibility_threshold)
        return self._post("/api/jupyter/settings", data)

    def set_display_settings(self, enabled_mod_types: dict = None,
                             enabled_meta_profiles: dict = None,
                             cached_layer_types: dict = None,
                             legacy_layer_inference: bool = None,
                             legacy_nuc_min_size: int = None,
                             click_target_layer: str = None,
                             footprint_analysis_layer: str = None,
                             fill_read_height: bool = None,
                             read_row_height: Union[int, str] = None,
                             read_display_mode: str = None,
                             all_reads_display_cap: int = None,
                             background_read_cap: int = None,
                             profile_read_cap: int = None,
                             show_coverage_histogram: bool = None,
                             max_region_for_reads: int = None,
                             show_genome_overview: bool = None) -> dict:
        """
        Push browser display/layer controls from a notebook.

        These settings mirror the View/Track/Labeling controls that affect what
        layers are visible or prefetched, without changing backend datasets.
        """
        data = {}
        if enabled_mod_types is not None:
            data["enabled_mod_types"] = dict(enabled_mod_types)
        if enabled_meta_profiles is not None:
            data["enabled_meta_profiles"] = dict(enabled_meta_profiles)
        if cached_layer_types is not None:
            data["cached_layer_types"] = dict(cached_layer_types)
        if legacy_layer_inference is not None:
            data["legacy_layer_inference"] = bool(legacy_layer_inference)
        if legacy_nuc_min_size is not None:
            data["legacy_nuc_min_size"] = int(legacy_nuc_min_size)
        if click_target_layer is not None:
            data["click_target_layer"] = self._normalize_annotation_layer(click_target_layer)
        if footprint_analysis_layer is not None:
            data["footprint_analysis_layer"] = self._normalize_annotation_layer(footprint_analysis_layer)
        if fill_read_height is not None:
            data["fill_read_height"] = bool(fill_read_height)
        if read_row_height is not None:
            data["read_row_height"] = read_row_height
        if read_display_mode is not None:
            data["read_display_mode"] = str(read_display_mode)
        if all_reads_display_cap is not None:
            data["all_reads_display_cap"] = int(all_reads_display_cap)
        if profile_read_cap is not None:
            background_read_cap = profile_read_cap
        if background_read_cap is not None:
            cap = int(background_read_cap)
            data["background_read_cap"] = cap if cap > 0 else None
        if show_coverage_histogram is not None:
            data["show_coverage_histogram"] = bool(show_coverage_histogram)
        if max_region_for_reads is not None:
            data["max_region_for_reads"] = int(max_region_for_reads)
        if show_genome_overview is not None:
            data["show_genome_overview"] = bool(show_genome_overview)
        result = self._post("/api/jupyter/settings", data)
        if legacy_layer_inference is not None or legacy_nuc_min_size is not None:
            # Also the workspace's own setting, which analyses and every open window use (and which open windows
            # follow); the queued tab update above only reaches a tab, and figures drawn with none.
            current = self._get("/api/legacy_layer_inference")
            self._post("/api/legacy_layer_inference", {
                "enabled": bool(current.get("enabled", True) if legacy_layer_inference is None else legacy_layer_inference),
                "nuc_min_size": int(current.get("nuc_min_size", 90) if legacy_nuc_min_size is None else legacy_nuc_min_size),
            })
        return result

    def set_legacy_layer_inference(self, enabled: bool = True, nuc_min_size: int = 90) -> dict:
        """Configure inferred TF/nuc/FIRE layers for legacy footprint-only files."""
        return self.set_display_settings(
            legacy_layer_inference=bool(enabled),
            legacy_nuc_min_size=int(nuc_min_size),
        )

    @staticmethod
    def _normalize_layer_toggle_key(layer: Any) -> str:
        """Normalize common UI/API aliases while preserving custom layer IDs."""
        raw = str(layer).strip()
        lookup = raw.lower().replace("-", "_")
        aliases = {
            "tf_layer": "tf",
            "nuc_layer": "nuc",
            "nucleosome": "nuc",
            "nucleosomes": "nuc",
            "msp": "fire",
            "msp_layer": "fire",
            "methyl_m6a": "m6a",
            "methyl_m5c": "m5c",
        }
        return aliases.get(lookup, raw)

    @classmethod
    def _normalize_annotation_layer(cls, layer: Any) -> Optional[str]:
        """Normalize a single analysis layer name while preserving custom layers."""
        if layer is None:
            return None
        raw = str(layer).strip()
        if not raw or raw.lower() in {"none", "null", "default", "all"}:
            return None
        return cls._normalize_layer_toggle_key(raw)

    @classmethod
    def _add_layer_param(cls, params: Dict[str, Any], layer: Any, key: str = "layer") -> None:
        normalized = cls._normalize_annotation_layer(layer)
        if normalized:
            params[key] = normalized

    @classmethod
    def _layer_toggle_map(
        cls,
        layers: Optional[Union[Dict[str, bool], str, Sequence[str]]] = None,
        layer_states: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, bool]:
        toggles: Dict[str, bool] = {}
        if isinstance(layers, dict):
            for layer, enabled in layers.items():
                toggles[cls._normalize_layer_toggle_key(layer)] = bool(enabled)
        elif layers is not None:
            for layer in cls._list_param(layers) or []:
                toggles[cls._normalize_layer_toggle_key(layer)] = True
        for layer, enabled in (layer_states or {}).items():
            if enabled is not None:
                toggles[cls._normalize_layer_toggle_key(layer)] = bool(enabled)
        return toggles

    def set_visible_layers(
        self,
        layers: Optional[Union[Dict[str, bool], str, Sequence[str]]] = None,
        **layer_states,
    ) -> dict:
        """
        Toggle read-level layer visibility from Python/Jupyter.

        Examples::

            client.set_visible_layers(tf=True, nuc=True, fire=False)
            client.set_visible_layers(["tf", "nuc"])
            client.set_visible_layers({"tf": True, "deam": False})

        ``msp`` is accepted as a legacy alias and is sent as ``fire``.
        """
        return self.set_display_settings(
            enabled_mod_types=self._layer_toggle_map(layers, layer_states)
        )

    def set_metaprofile_layers(
        self,
        layers: Optional[Union[Dict[str, bool], str, Sequence[str]]] = None,
        follow_active_layers: Optional[bool] = None,
        **layer_states,
    ) -> dict:
        """
        Show or hide the default metaprofile's layer sources from Python/Jupyter.

        The default metaprofile follows the Tracks layer toggles (each layer's
        source is shown exactly when its layer is on). Naming sources here sets
        them by hand, as editing the track does: if that changes what it shows,
        the track stops following (a map matching what it shows already, such
        as a replayed snapshot, keeps it following). ``follow_active_layers=True``
        makes it follow the layer toggles again (:meth:`set_metaprofile_follow`).

        Examples::

            b.set_metaprofile_layers(tf=False)            # hide TF; now manual
            b.set_metaprofile_layers(follow_active_layers=True)
        """
        data: Dict[str, Any] = {}
        toggles = self._layer_toggle_map(layers, layer_states)
        if toggles:
            data["enabled_meta_profiles"] = toggles
        if follow_active_layers is not None:
            data["metaprofile_follow_active_layers"] = bool(follow_active_layers)
        if not data:
            raise ValueError("Name metaprofile layers to show or hide, or pass follow_active_layers")
        return self._post("/api/jupyter/settings", data)

    def set_metaprofile_follow(self, follow: bool = True) -> dict:
        """The default metaprofile follows the Tracks layer toggles (True) or keeps its own sources (False)."""
        return self._post("/api/jupyter/settings", {"metaprofile_follow_active_layers": bool(follow)})

    def get_metaprofile_layers(self) -> dict:
        """What the open browser's default metaprofile shows: ``{"layers": {layer: True, ...},
        "follow_active_layers": bool or None}`` (None: no default metaprofile yet, or no browser has synced)."""
        settings = self.get_browser_settings() or {}
        return {"layers": dict(settings.get("enabled_meta_profiles") or {}),
                "follow_active_layers": settings.get("metaprofile_follow_active_layers")}

    def set_layer_cache(
        self,
        layers: Optional[Union[Dict[str, bool], str, Sequence[str]]] = None,
        **layer_states,
    ) -> dict:
        """
        Toggle which optional layers are prefetched into read-window caches.

        Use this when scripting high-coverage datasets from notebooks, e.g.
        ``client.set_layer_cache(fire=False, deam=False, m6a=True)``.
        """
        return self.set_display_settings(
            cached_layer_types=self._layer_toggle_map(layers, layer_states)
        )

    def set_coacc_settings(self, track_mode: str = None,
                           signal_type: str = None,
                           layer: str = None,
                           normalization: str = None,
                           scaling: str = None,
                           colormap: str = None,
                           min_coverage: int = None,
                           bin_size: int = None,
                           arc_threshold: float = None,
                           arc_max_arcs: int = None,
                           arc_min_distance: int = None,
                           v4c_viewpoint: dict = None,
                           **raw_settings) -> dict:
        """Push co-accessibility panel/track settings from Python/Jupyter.

        Pythonic argument names are converted to the browser's session keys.
        ``raw_settings`` can include already-serialized keys such as
        ``coaccTrackMode`` when replaying a saved snapshot.
        """
        settings = dict(raw_settings)
        if track_mode is not None:
            settings["coaccTrackMode"] = track_mode
        if signal_type is not None:
            settings["coaccSignalType"] = signal_type
        if layer is not None:
            settings["coaccLayer"] = self._normalize_annotation_layer(layer)
        if normalization is not None:
            settings["coaccNormalization"] = normalization
        if scaling is not None:
            settings["coaccScaling"] = scaling
        if colormap is not None:
            settings["coaccColormap"] = colormap
        if min_coverage is not None:
            settings["coaccMinCoverage"] = int(min_coverage)
        if bin_size is not None:
            settings["coaccBinSize"] = int(bin_size)
        if arc_threshold is not None:
            settings["coaccArcThreshold"] = float(arc_threshold)
        if arc_max_arcs is not None:
            settings["coaccArcMaxArcs"] = int(arc_max_arcs)
        if arc_min_distance is not None:
            settings["coaccArcMinDistance"] = int(arc_min_distance)
        if v4c_viewpoint is not None:
            viewpoint = dict(v4c_viewpoint)
            # The browser uses a viewpoint only on its own chromosome; one given
            # without it is the current view's.
            if viewpoint.get("chrom") is None:
                try:
                    chrom = (self.get_region() or {}).get("chrom")
                except Exception:
                    chrom = None
                if chrom:
                    viewpoint["chrom"] = chrom
            settings["coaccV4cViewpoint"] = viewpoint
        return self._post("/api/jupyter/settings", {"coacc_settings": settings})

    set_coaccessibility_settings = set_coacc_settings

    def set_browser_settings(self, **kwargs) -> dict:
        """Push browser settings using either aliases or raw snapshot keys."""
        raw_keys = {
            "analysis_sample_seed",
            "analysis_sample_count",
            "display_sample_count",
            "read_display_mode",
            "all_reads_display_cap",
            "background_read_cap",
            "spanning_only",
            "peaks_locked",
            "peak_rules",
            "selected_peaks",
            "peak_modes",
            "selected_read_ids",
            "peaks_by_rule",
            "cluster_feature_rules",
            "analysis_sort_rules",
            "analysis_filter_rules",
            "active_colormap",
            "cluster_method",
            "cluster_k",
            "small_footprint_threshold_bp",
            "accessibility_threshold",
            "capture_regions",
            "capture_padding",
            "catalog",
            "composite_tracks",
            "saved_tracks",
            "footprint_groups",
            "selected_genes",
            "transcription_state_filters",
            "primer_saved_primers",
            "primer_mode",
            "primer_cart_track_display",
            "enabled_mod_types",
            "enabled_meta_profiles",
            "cached_layer_types",
            "legacy_layer_inference",
            "legacy_nuc_min_size",
            "click_target_layer",
            "footprint_analysis_layer",
            "coacc_settings",
            "fill_read_height",
            "read_row_height",
            "show_coverage_histogram",
            "max_region_for_reads",
            "show_genome_overview",
            "open_panel",
            "close_panel",
            "hidden_strip_panels",
            "min_footprints",
            "min_fp_quality",
            "show_duplicate_reads",
            "show_qc_fail_reads",
            "show_diagnostic_layers",
            "minimized_bar_position",
            "metaprofile_follow_active_layers",
            "layer_color_overrides",
            "replace_layer_color_overrides",
            "user_layer_colors",
            "window_quant",
            "plot",
            "workspace",
            "hub_tab",
            "feature_selection",
        } | set(self.PARITY_SETTING_KEYS)
        if any(key in kwargs for key in raw_keys):
            kwargs = dict(kwargs)
            saved_defaults = kwargs.pop("user_layer_colors", None)
            result = self.apply_browser_settings(kwargs) if kwargs else {"success": True}
            if saved_defaults is not None:
                # Named explicitly: the open tab's saved defaults (a snapshot replay never sends them).
                result["user_layer_colors"] = self._post("/api/jupyter/settings", {"user_layer_colors": saved_defaults})
            return result
        return self.set_reproducibility(**kwargs)

    def get_browser_settings(self) -> dict:
        """Return the latest browser-synced reproducibility/peak settings."""
        result = self._get("/api/jupyter/settings")
        return result.get("settings", result)

    def get_analysis_state(self) -> dict:
        """Return browser-synced peaks, filters, capture regions, and track cart."""
        return self._get("/api/jupyter/analysis_state")

    def get_coacc_settings(self) -> dict:
        """Return browser-synced co-accessibility panel/track settings."""
        state = self.get_analysis_state()
        return state.get("coaccessibility", {})

    def get_session_manifest(self) -> dict:
        """Return the latest browser-synced reproducibility/session manifest."""
        result = self._get("/api/jupyter/session_manifest")
        return result.get("manifest", result)

    def save_session_manifest(self, filepath: str, text: bool = False) -> str:
        """Save the latest session manifest as JSON or a simple text report."""
        manifest = self.get_session_manifest()
        with open(filepath, "w", encoding="utf-8") as handle:
            if text:
                handle.write(self.format_session_manifest(manifest))
                handle.write("\n")
            else:
                json.dump(manifest, handle, indent=2)
                handle.write("\n")
        return filepath

    @staticmethod
    def format_session_manifest(manifest: dict) -> str:
        """Format a browser session manifest for lab notes or methods sections."""
        repro = manifest.get("reproducibility", {}) if isinstance(manifest, dict) else {}
        reference = manifest.get("reference", {}) if isinstance(manifest, dict) else {}
        viewport = manifest.get("viewport", {}) if isinstance(manifest, dict) else {}
        datasets = manifest.get("datasets", []) if isinstance(manifest, dict) else []
        labeling = manifest.get("labeling", {}) if isinstance(manifest, dict) else {}
        warnings = manifest.get("warnings", []) if isinstance(manifest, dict) else []
        footprint_rules = repro.get("footprintRules", {}) if isinstance(repro, dict) else {}
        if not isinstance(footprint_rules, dict):
            footprint_rules = {}
        footprint_layers = footprint_rules.get("layers", [])
        if not isinstance(footprint_layers, list):
            footprint_layers = []
        lines = [
            f"FiberBrowser session: {manifest.get('sessionName', 'Untitled session') if isinstance(manifest, dict) else 'Untitled session'}",
            f"Generated: {manifest.get('generatedAt', '') if isinstance(manifest, dict) else ''}",
            f"Viewport: {viewport.get('chrom', 'unknown')}:{viewport.get('start', 0)}-{viewport.get('end', 0)}",
            f"Reference: {reference.get('genome') or 'none'}" + (f" ({reference.get('fastaPath')})" if reference.get("fastaPath") else ""),
            f"Datasets: {len(datasets)}",
        ]
        for dataset in datasets:
            paths = "; ".join(dataset.get("paths", []) or ["no path"])
            layers = ",".join(dataset.get("layers", []) or [])
            lines.append(f"  - {dataset.get('label', dataset.get('id', 'dataset'))}: {paths}" + (f"; layers={layers}" if layers else ""))
        if isinstance(labeling, dict) and labeling:
            smoothing = labeling.get("displaySmoothing", {}) or {}
            opacities = labeling.get("layerOpacities", {}) or {}
            opacity_text = ", ".join(f"{layer}={opacity}" for layer, opacity in sorted(opacities.items())) or "none"
            smoothing_text = (
                f"on (x={smoothing.get('sigmaX', 0)}, y={smoothing.get('sigmaY', 0)})"
                if smoothing.get("enabled")
                else "off"
            )
            lines.extend([
                f"Labeling: {labeling.get('presetName', 'Default')}, "
                f"{labeling.get('rules', 0)} rules ({labeling.get('enabledRules', 0)} enabled)",
                f"Layer opacity: {opacity_text}",
                f"Display smoothing: {smoothing_text}",
                "Read backgrounds: "
                f"read={labeling.get('readBackgroundColor') or 'default'}, "
                f"no-read={labeling.get('noReadBackgroundColor') or 'default'}",
            ])
        lines.extend([
            f"Seed: {repro.get('seed')}",
            f"Analysis cap: {repro.get('analysisCap', 'off')}",
            f"Display cap: {repro.get('displayCap', 'off')}",
            f"Peaks: {repro.get('selectedPeaks', 0)} selected, locked={repro.get('peaksLocked')}",
            f"Clustering: {repro.get('clusterMethod')}, k={repro.get('clusterK')}",
            "Footprint rules: "
            f"{footprint_rules.get('total', 0)} total, "
            f"{footprint_rules.get('enabled', 0)} enabled, "
            f"{footprint_rules.get('pinned', 0)} pinned"
            + (f", layers={','.join(str(layer) for layer in footprint_layers)}" if footprint_layers else ""),
        ])
        if warnings:
            lines.append("Warnings:")
            lines.extend(f"  - {w}" for w in warnings)
        else:
            lines.append("Warnings: none")
        return "\n".join(lines)

    def get_peak_state(self) -> dict:
        """Return browser-synced peak rules, locked peaks, and selected peaks."""
        state = self.get_analysis_state()
        return {
            "peaks_locked": state.get("peaks_locked"),
            "peak_rules": state.get("peak_rules", []),
            "selected_peaks": state.get("selected_peaks", []),
            "selected_peak_count": state.get("selected_peak_count", 0),
            "peaks_by_rule": state.get("peaks_by_rule", {}),
            "peak_modes": state.get("peak_modes", {}),
        }

    def get_capture_regions(self) -> List[dict]:
        """Return browser-synced capture cart regions."""
        return self.get_analysis_state().get("capture_regions", [])

    def get_footprint_rules(self) -> List[dict]:
        """Return browser-synced saved footprint list (Binding > Saved) rules."""
        return self.get_analysis_state().get("footprint_groups", [])

    def get_analysis_rules(self) -> dict:
        """Return browser-synced Analysis Rules panel definitions."""
        state = self.get_analysis_state()
        rules = state.get("analysis_rules") or {}
        return {
            "cluster_feature_rules": rules.get("cluster_feature_rules", state.get("cluster_feature_rules", [])) or [],
            "analysis_sort_rules": rules.get("analysis_sort_rules", state.get("analysis_sort_rules", [])) or [],
            "analysis_filter_rules": rules.get("analysis_filter_rules", state.get("analysis_filter_rules", [])) or [],
        }

    def get_primer_cart(self) -> dict:
        """Return browser-synced primer cart state from the Primer Design panel."""
        primers = self.get_analysis_state().get("primers") or {}
        return {
            "saved_primers": primers.get("saved_primers", []),
            "mode": primers.get("mode"),
            "cart_track_display": primers.get("cart_track_display"),
        }

    def set_primer_cart(self, saved_primers: Sequence[dict] = None,
                        mode: str = None,
                        cart_track_display: str = None) -> dict:
        """Replace Primer Design cart state in the live browser."""
        data = {}
        if saved_primers is not None:
            data["primer_saved_primers"] = list(saved_primers)
        if mode is not None:
            data["primer_mode"] = mode
        if cart_track_display is not None:
            data["primer_cart_track_display"] = cart_track_display
        return self._post("/api/jupyter/settings", data)

    def set_analysis_rules(self, cluster_feature_rules: Sequence[dict] = None,
                           analysis_sort_rules: Sequence[dict] = None,
                           analysis_filter_rules: Sequence[dict] = None) -> dict:
        """Replace Analysis Rules panel definitions from Python/Jupyter.

        Named nucleosome-class conditions (``nucNamed``; removed in 3.1) are
        dropped with a warning, as the browser drops them from saved rules.
        """
        data = {}
        if cluster_feature_rules is not None:
            data["cluster_feature_rules"] = self._strip_nuc_named(list(cluster_feature_rules), "cluster rules")
        if analysis_sort_rules is not None:
            data["analysis_sort_rules"] = self._strip_nuc_named(list(analysis_sort_rules), "sort rules")
        if analysis_filter_rules is not None:
            data["analysis_filter_rules"] = self._strip_nuc_named(list(analysis_filter_rules), "filter rules")
        return self._post("/api/jupyter/settings", data)

    # Named nucleosome classes (small, hexasome, octasome, chromatosome) were removed in 3.1: FiberHMM 3.2 no longer
    # writes them and the browser drops such conditions from saved rules, presets and sessions with one notice.
    NUC_NAMED_KEYS = ("nucNamed", "nuc_named")

    @classmethod
    def _strip_nuc_named(cls, value: Any, what: str = "rules") -> Any:
        """A copy of ``value`` without named nucleosome-class conditions; warns with the count dropped."""
        dropped = [0]

        def walk(node):
            if isinstance(node, dict):
                out = {}
                for key, item in node.items():
                    if key in cls.NUC_NAMED_KEYS:
                        if item not in (None, [], "", {}):
                            dropped[0] += 1
                        continue
                    out[key] = walk(item)
                return out
            if isinstance(node, list):
                return [walk(item) for item in node]
            return node

        cleaned = walk(value)
        if dropped[0]:
            import warnings
            warnings.warn(
                f"Dropped {dropped[0]} named nucleosome-class condition(s) from the {what}: named classes were "
                "removed in FiberBrowser 3.1 (coarse classes, z and posterior remain).",
                UserWarning, stacklevel=3)
        return cleaned

    def set_cluster_feature_rules(self, rules: Sequence[dict]) -> dict:
        """Replace Cluster-tab feature rules in the Analysis Rules panel."""
        return self.set_analysis_rules(cluster_feature_rules=rules)

    def set_analysis_sort_rules(self, rules: Sequence[dict]) -> dict:
        """Replace Sort-tab rules in the Analysis Rules panel."""
        return self.set_analysis_rules(analysis_sort_rules=rules)

    def set_analysis_filter_rules(self, rules: Sequence[dict]) -> dict:
        """Replace Filter-tab rules in the Analysis Rules panel."""
        return self.set_analysis_rules(analysis_filter_rules=rules)

    def save_analysis_rules_json(self, filepath: str) -> str:
        """Save browser-synced cluster/sort/filter analysis rules as JSON."""
        with open(filepath, "w", encoding="utf-8") as handle:
            json.dump(self.get_analysis_rules(), handle, indent=2)
            handle.write("\n")
        return filepath

    def load_analysis_rules_json(self, filepath: str) -> dict:
        """Load a JSON file written by ``save_analysis_rules_json`` or the UI."""
        with open(filepath, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, list):
            return self.set_analysis_rules(cluster_feature_rules=payload)
        return self.set_analysis_rules(
            cluster_feature_rules=payload.get("cluster_feature_rules", payload.get("clusterFeatureRules")),
            analysis_sort_rules=payload.get("analysis_sort_rules", payload.get("analysisSortRules")),
            analysis_filter_rules=payload.get("analysis_filter_rules", payload.get("analysisFilterRules")),
        )

    def get_footprint_rule_summary(self) -> dict:
        """Return the session-manifest summary of saved footprint list (Binding > Saved) rules."""
        manifest = self.get_session_manifest()
        repro = manifest.get("reproducibility", {}) if isinstance(manifest, dict) else {}
        summary = repro.get("footprintRules", {}) if isinstance(repro, dict) else {}
        if isinstance(summary, dict) and summary:
            return summary

        groups = self.get_footprint_rules()
        layer_labels = {"tf": "TF", "fire": "FIRE", "msp": "FIRE", "nuc": "Nuc"}
        layers = sorted({
            layer_labels.get(group.get("layer"), group.get("layer") or "Base intervals")
            for group in groups
        })
        return {
            "total": len(groups),
            "enabled": sum(1 for group in groups if group.get("enabled", True)),
            "pinned": sum(
                1 for group in groups
                if group.get("referenceAbsStart") is not None and group.get("referenceAbsEnd") is not None
            ),
            "layers": layers,
            "rules": groups,
        }

    def set_footprint_rules(self, groups: Sequence[dict]) -> dict:
        """Replace the live browser saved footprint list (Binding > Saved) from Python."""
        return self._post("/api/jupyter/settings", {"footprint_groups": list(groups)})

    def set_capture_regions(self, regions: List[dict], padding: int = None) -> dict:
        """Replace the browser capture cart from Python."""
        data = {"capture_regions": list(regions)}
        if padding is not None:
            data["capture_padding"] = int(padding)
        return self._post("/api/jupyter/settings", data)

    def get_transcription_state_selection(self) -> dict:
        """Return selected genes and filter settings synced from the browser."""
        state = self.get_analysis_state()
        return {
            "selected_genes": state.get("selected_genes", []),
            "transcription_state_filters": state.get("transcription_state_filters", {}),
        }

    def set_selected_genes(self, genes: Sequence[dict]) -> dict:
        """Replace the live browser's selected genes used by Pol II analyses."""
        return self._post("/api/jupyter/settings", {"selected_genes": list(genes)})

    def set_transcription_state_filters(self, filters: dict) -> dict:
        """Replace the Transcription State panel filter settings."""
        return self._post("/api/jupyter/settings", {"transcription_state_filters": dict(filters or {})})

    def get_active_filters(self) -> dict:
        """Return active Labeling preset and analysis quality filters."""
        state = self.get_analysis_state()
        return {
            "active_colormap": state.get("active_colormap"),
            "active_quality_filters": state.get("active_quality_filters", []),
        }

    def get_track_cart(self) -> dict:
        """Return browser-synced track catalog/cart/saved-presets state."""
        state = self.get_analysis_state()
        return {
            "catalog": state.get("catalog", []),
            "composite_tracks": state.get("composite_tracks", []),
            "saved_tracks": state.get("saved_tracks", []),
        }

    def set_track_cart(self, catalog: List[dict] = None,
                       composite_tracks: List[dict] = None,
                       saved_tracks: List[dict] = None) -> dict:
        """Replace browser track catalog/cart pieces from Python."""
        data = {}
        if catalog is not None:
            data["catalog"] = list(catalog)
        if composite_tracks is not None:
            data["composite_tracks"] = list(composite_tracks)
        if saved_tracks is not None:
            data["saved_tracks"] = list(saved_tracks)
        return self._post("/api/jupyter/settings", data)

    def get_cluster_state(self) -> dict:
        """Return browser-synced cluster assignments, cluster order, and read order."""
        return self.get_analysis_state().get("clusters", {})

    @classmethod
    def normalize_panel_type(cls, panel_type: str) -> str:
        """Return the canonical browser panel id for a user-facing alias."""
        panel = str(panel_type).strip()
        key = panel.lower().replace("_", "-").replace(" ", "-")
        return cls.ANALYSIS_PANEL_ALIASES.get(key, panel)

    @classmethod
    def _panel_type_sequence(cls, panel_types: Sequence[str]) -> List[str]:
        if isinstance(panel_types, str):
            return [panel_types]
        return list(panel_types)

    @classmethod
    def known_panel_types(cls) -> List[str]:
        """Return canonical built-in panel ids accepted by the browser strip."""
        return list(cls.ANALYSIS_PANEL_TYPES)

    def get_panel_state(self) -> dict:
        """Return active panels, hidden strip panels, and known built-in ids."""
        state = self.get_analysis_state()
        return {
            "active_panels": state.get("active_panels", []),
            "hidden_strip_panels": state.get("hidden_strip_panels", []),
            "known_panel_types": self.known_panel_types(),
            "aliases": dict(self.ANALYSIS_PANEL_ALIASES),
        }

    def open_panel(self, panel_type: str) -> dict:
        """Open an analysis panel in the live browser from Python/Jupyter.

        In FiberBrowser 3.2 (the hub workspace on, the default), ``'footprint-analysis'``, ``'accessibility'`` and
        ``'nucleosomes'`` (and their aliases) open the docked Feature hub at its Find tab (Footprint classes, NFR
        families, Nucleosomes) instead of a panel. ``'transcription-state'`` (``'transcription'``): the Transcription
        panel was removed in 3.2, so it opens Find › State rules (``set_hub_tab('state-rules')`` does the same). A
        browser that turned the hub workspace off (``?hub_workspace=0``, 3.2.x only) opens the panels as in 3.1.

        In FiberBrowser 3.2.1 ``'variants'``, ``'snps'``, ``'svs'`` and ``'genotype'`` open the Variants panel.
        ``'insertion-lens'``, ``'insertion'``, ``'insertions'``, ``'lens'`` and ``'identify'`` open it at Inspect
        (the Insertion lens is Variants › Inspect › Reads); the reply carries a ``note`` saying so. ``'graph'`` and
        ``'graph-view'`` still open the standalone graph view."""
        key = str(panel_type).strip().lower().replace("_", "-").replace(" ", "-")
        if key in self.VARIANTS_INSPECT_ALIASES:
            # The retired panel type: the browser opens Variants › Inspect › Reads (classic layout: the lens panel).
            reply = self._post("/api/jupyter/settings", {"open_panel": "insertion-lens"})
            if isinstance(reply, dict):
                reply = {**reply, "note": self.VARIANTS_INSPECT_NOTE}
            return reply
        return self._post("/api/jupyter/settings", {"open_panel": self.normalize_panel_type(panel_type)})

    def close_panel(self, panel_type: str) -> dict:
        """Close an analysis panel in the live browser from Python/Jupyter.

        A retired Insertion lens name (``'insertion-lens'``, ``'lens'``, ...) closes what :meth:`open_panel` opened
        with it: the Variants panel (3.2.1), or the Insertion lens panel in a browser with ``?variants_classic=1``."""
        key = str(panel_type).strip().lower().replace("_", "-").replace(" ", "-")
        if key in self.VARIANTS_INSPECT_ALIASES:
            # The retired panel type, as open_panel sends it: the browser resolves it the same way.
            return self._post("/api/jupyter/settings", {"close_panel": "insertion-lens"})
        return self._post("/api/jupyter/settings", {"close_panel": self.normalize_panel_type(panel_type)})

    def set_hidden_panels(self, panel_types: Sequence[str]) -> dict:
        """Replace analysis-strip hidden panel settings."""
        hidden = []
        seen = set()
        for panel_type in self._panel_type_sequence(panel_types):
            panel = self.normalize_panel_type(panel_type)
            if panel in seen:
                continue
            seen.add(panel)
            hidden.append(panel)
        return self._post("/api/jupyter/settings", {"hidden_strip_panels": hidden})

    def show_strip_panels(self, panel_types: Sequence[str] = ()) -> dict:
        """Unhide selected strip panels, or show all panels when omitted."""
        if not panel_types:
            return self.set_hidden_panels([])
        current_hidden = [
            self.normalize_panel_type(panel)
            for panel in self.get_panel_state().get("hidden_strip_panels", [])
        ]
        show = {self.normalize_panel_type(panel) for panel in self._panel_type_sequence(panel_types)}
        return self.set_hidden_panels([panel for panel in current_hidden if panel not in show])

    def hide_strip_panels(self, panel_types: Sequence[str]) -> dict:
        """Hide selected panels from the analysis strip without closing them."""
        current_hidden = [
            self.normalize_panel_type(panel)
            for panel in self.get_panel_state().get("hidden_strip_panels", [])
        ]
        return self.set_hidden_panels([*current_hidden, *self._panel_type_sequence(panel_types)])

    def drive_browser(self, *, session: str = None, seed: str = None,
                      analysis_cap: int = None, display_cap: int = None,
                      spanning: bool = None, peaks: Sequence[dict] = None,
                      peak_rules: Sequence[dict] = None,
                      footprint_rules: Sequence[dict] = None,
                      capture_regions: Sequence[dict] = None,
                      track_cart: dict = None,
                      panels: Sequence[str] = None) -> dict:
        """Apply a reproducible browser state bundle from a notebook.

        This is a convenience orchestrator over the explicit methods: load a
        session, push reproducibility controls, reload peaks/rules, restore
        capture/cart state, and open requested panels.
        """
        result = {"success": True}
        if session:
            result["session"] = self.load_session(session)
        if any(v is not None for v in (seed, analysis_cap, display_cap, spanning)):
            result["reproducibility"] = self.set_reproducibility(
                seed=seed,
                analysis_cap=analysis_cap,
                display_cap=display_cap,
                spanning=spanning,
            )
        if peaks is not None:
            result["peaks"] = self.set_peaks(list(peaks), lock=True, select=True, replace_existing=True)
        if peak_rules is not None:
            result["peak_rules"] = self.set_peak_rules(list(peak_rules), lock=True, clear_peaks=False)
        if footprint_rules is not None:
            result["footprint_rules"] = self.set_footprint_rules(list(footprint_rules))
        if capture_regions is not None:
            result["capture_regions"] = self.set_capture_regions(list(capture_regions))
        if track_cart is not None:
            result["track_cart"] = self.set_track_cart(
                catalog=track_cart.get("catalog"),
                composite_tracks=track_cart.get("composite_tracks"),
                saved_tracks=track_cart.get("saved_tracks"),
            )
        if panels is not None:
            result["panels"] = [self.open_panel(panel) for panel in panels]
        return result

    def cluster_synced_peaks(self, chrom: str = None, start: int = None,
                             end: int = None, dataset_ids: List[str] = None,
                             method: str = None, k: int = None,
                             spanning: bool = None, max_reads: int = None,
                             sample_seed: str = None,
                             cluster_feature_rules: Sequence[dict] = None) -> dict:
        """Run ``cluster_all`` using the browser-synced locked/selected peaks."""
        state = self.get_analysis_state()
        repro = state.get("reproducibility", {})
        if chrom is None or start is None or end is None:
            region = self.get_region()
            chrom = chrom or region["chrom"]
            start = int(start if start is not None else region["start"])
            end = int(end if end is not None else region["end"])
        selected = set(state.get("selected_peaks", []) or [])
        # The browser keeps each selected peak's feature mode in peak_modes
        # (JSON keys are strings); unset means accessibility, as in the browser.
        peak_modes = {str(k): v for k, v in (state.get("peak_modes") or {}).items() if v}
        peak_regions = []
        for peaks in (state.get("peaks_by_rule", {}) or {}).values():
            for peak in peaks or []:
                if selected and peak.get("index") not in selected:
                    continue
                if "start" in peak and "end" in peak:
                    peak_regions.append({
                        "start": int(peak["start"]),
                        "end": int(peak["end"]),
                        "mode": peak_modes.get(str(peak.get("index")), "accessibility"),
                    })
        if not peak_regions:
            peak_regions = [
                {"start": int(p["start"]), "end": int(p["end"]), "mode": p.get("mode", "accessibility")}
                for p in self.get_peaks(selected_only=True, as_dataframe=False)
                if "start" in p and "end" in p
            ]
        if not peak_regions:
            return {"results": {}, "error": "No synced selected peaks available"}
        kwargs = {}
        if max_reads is not None:
            kwargs["max_reads"] = int(max_reads)
        if sample_seed or repro.get("analysis_sample_seed"):
            kwargs["sample_seed"] = sample_seed or repro.get("analysis_sample_seed")
        if cluster_feature_rules is None:
            cluster_feature_rules = (state.get("analysis_rules") or {}).get("cluster_feature_rules") or state.get("cluster_feature_rules")
        if cluster_feature_rules:
            kwargs["cluster_feature_rules"] = list(cluster_feature_rules)
        return self.cluster_all(
            peak_regions=peak_regions,
            k=int(k if k is not None else (repro.get("cluster_k") or 10)),
            method=method or repro.get("cluster_method") or "kmeans",
            dataset_ids=dataset_ids,
            chrom=chrom,
            start=start,
            end=end,
            spanning=bool(spanning if spanning is not None else repro.get("spanning_only", False)),
            **kwargs,
        )

    def sync_jupyter_browser_settings(self, settings: dict) -> dict:
        """Store a browser settings snapshot using the same endpoint as the UI."""
        return self._post("/api/jupyter/settings/sync", dict(settings))

    def sync_browser_settings(self, settings: dict) -> dict:
        """Alias for ``sync_jupyter_browser_settings``."""
        return self.sync_jupyter_browser_settings(settings)

    def save_browser_settings_json(self, filepath: str) -> str:
        """Save current browser settings snapshot as JSON and return filepath."""
        with open(filepath, "w", encoding="utf-8") as handle:
            json.dump({"settings": self.get_browser_settings()}, handle, indent=2)
            handle.write("\n")
        return filepath

    PARITY_SETTING_KEYS = frozenset({
        "min_footprints", "min_fp_quality", "show_duplicate_reads", "show_qc_fail_reads", "show_diagnostic_layers",
        "minimized_bar_position", "metaprofile_follow_active_layers", "layer_color_overrides", "replace_layer_color_overrides",
        "user_layer_colors", "window_quant", "plot", "workspace", "reversed", "hub_tab", "feature_selection",
    })

    def apply_browser_settings(self, settings: dict, apply_peak_rules: bool = True,
                               clear_peaks: bool = True, rescan: bool = False) -> dict:
        """Apply a settings snapshot captured with ``get_browser_settings``."""
        settings = dict(settings.get("settings", settings))
        result = {"success": True}

        update = {
            key: settings[key]
            for key in (
                "analysis_sample_seed",
                "analysis_sample_count",
                "display_sample_count",
                "read_display_mode",
                "all_reads_display_cap",
                "background_read_cap",
                "spanning_only",
                "active_colormap",
                "selected_peaks",
                "peak_modes",
                "peaks_by_rule",
                "cluster_feature_rules",
                "analysis_sort_rules",
                "analysis_filter_rules",
                "cluster_method",
                "cluster_k",
                "small_footprint_threshold_bp",
                "accessibility_threshold",
                "capture_regions",
                "capture_padding",
                "catalog",
                "composite_tracks",
                "saved_tracks",
                "footprint_groups",
                "selected_genes",
                "transcription_state_filters",
                "primer_saved_primers",
                "primer_mode",
                "primer_cart_track_display",
                "enabled_mod_types",
                "enabled_meta_profiles",
                "cached_layer_types",
                "legacy_layer_inference",
                "legacy_nuc_min_size",
                "click_target_layer",
                "footprint_analysis_layer",
                "coacc_settings",
                "fill_read_height",
                "read_row_height",
                "show_coverage_histogram",
                "max_region_for_reads",
                "show_genome_overview",
                "hidden_strip_panels",
                "open_panel",
                "close_panel",
                "min_footprints",
                "min_fp_quality",
                "show_duplicate_reads",
                "show_qc_fail_reads",
                "show_diagnostic_layers",
                "minimized_bar_position",
                "metaprofile_follow_active_layers",
                "layer_color_overrides",
                "replace_layer_color_overrides",
                "window_quant",
                "plot",
                "workspace",
                "reversed",
                "hub_tab",
                "feature_selection",
            )
            # A None among the 3.1 keys is "not reported" (no default metaprofile yet, ...), not a value.
            if key in settings and (settings[key] is not None or key not in self.PARITY_SETTING_KEYS)
        }
        # A snapshot's layer colours are the whole set: they replace the session's. Its Plots builder plot reopens
        # (before the snapshot's workspace applies), with its BED region sets. The saved default colours belong to a
        # computer, not a snapshot: they are never replayed (set_default_layer_colors sets them).
        if isinstance(settings.get("layer_color_overrides"), dict) and "replace_layer_color_overrides" not in settings:
            update["replace_layer_color_overrides"] = True
        # The hub's tab as the snapshot reported it (get_hub_state()["tab"]).
        hub = settings.get("hub")
        if "hub_tab" not in update and isinstance(hub, dict) and isinstance(hub.get("tab"), str) and hub.get("tab"):
            update["hub_tab"] = self._hub_tab_id(hub["tab"])
        # The class / hit selection as the snapshot reported it (get_feature_selection()["refs"]).
        sel = hub.get("selection") if isinstance(hub, dict) else None
        if "feature_selection" not in update and isinstance(sel, dict) and isinstance(sel.get("refs"), list):
            update["feature_selection"] = {"mode": "replace", "refs": [dict(r) for r in sel["refs"] if isinstance(r, dict)]}
        builder = settings.get("plots_workspace")
        if "plot" not in update and isinstance(builder, dict) and isinstance(builder.get("current"), dict):
            update["plot"] = builder["current"]
            if isinstance(builder.get("regionSets"), list):
                update["plots_region_sets"] = builder["regionSets"]
            update.setdefault("workspace", "browser")
        if update:
            result["settings"] = self._post("/api/jupyter/settings", update)

        peak_rules = settings.get("peak_rules")
        if apply_peak_rules and isinstance(peak_rules, list):
            result["peak_rules"] = self.set_peak_rules(
                peak_rules,
                lock=settings.get("peaks_locked"),
                clear_peaks=clear_peaks,
                rescan=rescan,
            )
        elif "peaks_locked" in settings:
            result["peak_lock"] = self.set_peak_lock(bool(settings["peaks_locked"]))

        selected_read_ids = settings.get("selected_read_ids")
        if isinstance(selected_read_ids, dict):
            result["selected_read_ids"] = {
                str(dataset_id): self.set_jupyter_selection(list(read_ids or []), dataset_id=str(dataset_id))
                for dataset_id, read_ids in selected_read_ids.items()
            }

        return result

    def load_browser_settings_json(self, filepath: str, **kwargs) -> dict:
        """Load and apply a JSON settings snapshot saved from the browser."""
        with open(filepath, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return self.apply_browser_settings(payload, **kwargs)

    def set_labeling_preset(self, colormap: dict, apply_quality_filters: bool = True) -> dict:
        """
        Push the active Labeling preset into the live browser.

        ``colormap`` is the JSON object exported by the browser's
        Labeling panel. The key is kept for session/API
        compatibility, but user-facing docs call this a labeling preset. It
        includes labeling rules, quality gates,
        analysis quality filters, display quality shading, and TF overlay
        settings.
        """
        preset = self._strip_nuc_named(self._json_safe(dict(colormap)), "labeling preset")
        if isinstance(preset, dict):
            for filt in preset.get("qualityFilters") or []:
                if not isinstance(filt, dict):
                    continue
                layer = filt.get("layer", "*")
                filt["layer"] = (
                    "*" if str(layer or "*").strip() == "*"
                    else (self._normalize_annotation_layer(layer) or "*")
                )
            for rule in preset.get("rules") or []:
                if not isinstance(rule, dict):
                    continue
                if isinstance(rule.get("targetLayers"), list):
                    normalized_layers = []
                    for layer in rule["targetLayers"]:
                        normalized = self._normalize_annotation_layer(layer)
                        if normalized and normalized not in normalized_layers:
                            normalized_layers.append(normalized)
                    rule["targetLayers"] = normalized_layers
        result = self._post("/api/jupyter/settings", {
            "active_colormap": preset,
        })
        if apply_quality_filters and isinstance(preset, dict) and "qualityFilters" in preset:
            result = dict(result or {})
            result["quality_filters"] = self.set_quality_filters(preset.get("qualityFilters") or [])
        return result

    def load_labeling_json(self, filepath: str, apply_quality_filters: bool = True) -> dict:
        """Load a Labeling JSON export into the live browser."""
        with open(filepath, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict) or not isinstance(payload.get("rules"), list):
            raise ValueError("Labeling JSON must be a preset object with a `rules` list")
        return self.set_labeling_preset(payload, apply_quality_filters=apply_quality_filters)

    def save_labeling_json(self, filepath: str) -> str:
        """Save the currently synced browser Labeling preset as JSON."""
        colormap = self.get_browser_settings().get("active_colormap")
        if not colormap:
            raise ValueError("No active Labeling preset has been synced from the browser yet")
        with open(filepath, "w", encoding="utf-8") as handle:
            json.dump(colormap, handle, indent=2)
            handle.write("\n")
        return filepath

    def set_colormap(self, colormap: dict, **kwargs) -> dict:
        """Backward-compatible alias for ``set_labeling_preset``."""
        return self.set_labeling_preset(colormap, **kwargs)

    def load_colormap_json(self, filepath: str, **kwargs) -> dict:
        """Backward-compatible alias for ``load_labeling_json``."""
        return self.load_labeling_json(filepath, **kwargs)

    def save_colormap_json(self, filepath: str) -> str:
        """Backward-compatible alias for ``save_labeling_json``."""
        return self.save_labeling_json(filepath)

    def get_labeling_preset(self) -> dict:
        """Return a copy of the currently synced Labeling preset."""
        preset = self.get_browser_settings().get("active_colormap")
        if not isinstance(preset, dict) or not isinstance(preset.get("rules"), list):
            raise ValueError("No active Labeling preset has been synced from the browser yet")
        return json.loads(json.dumps(preset))

    @staticmethod
    def _normalize_hex_color(color: str, field: str) -> str:
        value = str(color).strip()
        if (
            len(value) == 7
            and value[0] == "#"
            and all(char in "0123456789abcdefABCDEF" for char in value[1:])
        ):
            return value.lower()
        raise ValueError(f"{field} must be a #RRGGBB color")

    @staticmethod
    def _bounded_float(value: Any, field: str, lower: float, upper: float) -> float:
        numeric = float(value)
        if not math.isfinite(numeric) or numeric < lower or numeric > upper:
            raise ValueError(f"{field} must be between {lower:g} and {upper:g}")
        return numeric

    def set_labeling_display(self, *, read_background: str = None,
                             no_read_background: str = None,
                             smoothing_enabled: bool = None,
                             smoothing_sigma_x: float = None,
                             smoothing_sigma_y: float = None,
                             layer_opacities: Dict[str, float] = None,
                             edge_mode: str = None,
                             edge_apply_nuc: bool = None,
                             edge_apply_tf: bool = None,
                             apply_quality_filters: bool = True) -> dict:
        """Update Labeling display controls from Python/Jupyter.

        These fields are part of the active labeling preset, so they are saved
        with sessions and exported labeling JSON. ``layer_opacities`` accepts
        canonical layers and aliases such as ``msp`` -> ``fire``.
        """
        preset = self.get_labeling_preset()

        if read_background is not None:
            preset["readBackgroundColor"] = self._normalize_hex_color(read_background, "read_background")

        if no_read_background is not None:
            color = self._normalize_hex_color(no_read_background, "no_read_background")
            preset["noReadBackgroundColor"] = color
            preset["backgroundColor"] = color

        if any(value is not None for value in (smoothing_enabled, smoothing_sigma_x, smoothing_sigma_y)):
            current = preset.get("displaySmoothing")
            if not isinstance(current, dict):
                current = {}
            smoothing = {
                "enabled": bool(current.get("enabled", False)),
                "sigmaX": self._bounded_float(current.get("sigmaX", 0), "smoothing_sigma_x", 0, 10),
                "sigmaY": self._bounded_float(current.get("sigmaY", 0), "smoothing_sigma_y", 0, 10),
            }
            if smoothing_enabled is not None:
                smoothing["enabled"] = bool(smoothing_enabled)
            if smoothing_sigma_x is not None:
                smoothing["sigmaX"] = self._bounded_float(smoothing_sigma_x, "smoothing_sigma_x", 0, 10)
            if smoothing_sigma_y is not None:
                smoothing["sigmaY"] = self._bounded_float(smoothing_sigma_y, "smoothing_sigma_y", 0, 10)
            preset["displaySmoothing"] = smoothing

        if layer_opacities is not None:
            if not isinstance(layer_opacities, dict):
                raise ValueError("layer_opacities must be a dict of layer -> opacity")
            current = preset.get("layerOpacities")
            opacities = dict(current) if isinstance(current, dict) else {}
            for layer, opacity in layer_opacities.items():
                normalized = self._normalize_annotation_layer(layer)
                if not normalized:
                    raise ValueError(f"Invalid layer opacity key: {layer!r}")
                opacities[normalized] = self._bounded_float(opacity, f"opacity for {normalized}", 0, 1)
            preset["layerOpacities"] = opacities

        if any(value is not None for value in (edge_mode, edge_apply_nuc, edge_apply_tf)):
            # Edges: 'strict' = conservative span, 'soft' = gradient by edge
            # confidence, 'loose' = liberal boundary.
            edges = dict(preset.get("edgeAmbiguity") or {})
            if edge_mode is not None:
                if edge_mode not in ("strict", "soft", "loose"):
                    raise ValueError("edge_mode must be 'strict', 'soft' or 'loose'")
                edges["mode"] = edge_mode
            if edge_apply_nuc is not None:
                edges["applyNuc"] = bool(edge_apply_nuc)
            if edge_apply_tf is not None:
                edges["applyTf"] = bool(edge_apply_tf)
            preset["edgeAmbiguity"] = edges

        return self.set_labeling_preset(preset, apply_quality_filters=apply_quality_filters)

    def set_layer_opacity(self, layer: str, opacity: float,
                          apply_quality_filters: bool = True) -> dict:
        """Set one Labeling layer opacity from Python/Jupyter."""
        return self.set_labeling_display(
            layer_opacities={layer: opacity},
            apply_quality_filters=apply_quality_filters,
        )

    def add_labeling_rule(self, name: str, color: str = "#888888",
                          size_min: int = 1, size_max: Optional[int] = None,
                          target_layers: Sequence[str] = None,
                          conditions: Sequence[dict] = None,
                          quality_gates: Sequence[dict] = None,
                          enabled: bool = True) -> dict:
        """Append one labeling rule to the live browser preset.

        Use this for reproducible notebook-driven labeling. Field names map
        directly to the browser JSON schema: ``targetLayers``, ``conditions``,
        and ``qualityGates``.
        """
        preset = self.get_labeling_preset()
        rule = {
            "id": f"nb_{uuid.uuid4().hex[:8]}",
            "name": name,
            "color": color,
            "sizeMin": int(size_min),
            "sizeMax": None if size_max is None else int(size_max),
            "targetLayers": list(target_layers or []),
            "conditions": list(conditions or []),
            "qualityGates": list(quality_gates or []),
            "enabled": bool(enabled),
        }
        preset["rules"].append(rule)
        return self.set_labeling_preset(preset)

    def add_pol2_gene_exclusion_rule(self, gene_name: str = None, gene_id: str = None,
                                     name: str = None, color: str = "#ff69b4",
                                     size_min: int = 35, size_max: int = 65) -> dict:
        """Append a Pol II-sized footprint rule excluding one gene.

        This mirrors the browser's "Pol II footprints NOT in gene X" quick-add
        control and is intended for reproducible overlapping-gene exclusions.
        Supply at least one of ``gene_name`` or ``gene_id``.
        """
        if not gene_name and not gene_id:
            raise ValueError("Supply gene_name or gene_id")
        label = gene_name or gene_id
        return self.add_labeling_rule(
            name=name or f"Pol II not {label}",
            color=color,
            size_min=size_min,
            size_max=size_max,
            conditions=[{
                "target": "gene",
                "geneId": gene_id,
                "geneName": gene_name,
                "negate": True,
            }],
        )

    def set_peak_rules(self, rules: Sequence[dict], lock: bool = None,
                       clear_peaks: bool = True, rescan: bool = False) -> dict:
        """
        Push exact peak-rule settings into the live browser.

        Args:
            rules: List of Peak Rule dictionaries, matching the UI JSON export.
            lock: Optional peak-lock state to apply after import. ``None`` leaves
                the browser's current lock state unchanged.
            clear_peaks: Clear stale peak calls and signal caches after changing rules.
            rescan: Ask the browser to rescan enabled non-custom rules after import.
        """
        body = {
            "rules": [self._json_safe(dict(rule)) for rule in rules],
            "lock": lock,
            "clear_peaks": bool(clear_peaks),
            "rescan": bool(rescan),
        }
        return self._post("/api/jupyter/peak_rules", body)

    def set_peak_lock(self, locked: bool = True) -> dict:
        """Set the live browser peak-lock state without changing peak rules."""
        return self._post("/api/jupyter/peak_rules", {
            "rules": [],
            "lock": bool(locked),
            "clear_peaks": False,
            "rescan": False,
        })

    def lock_peaks(self) -> dict:
        """Lock current browser peaks so autoscan cannot move them."""
        return self.set_peak_lock(True)

    def unlock_peaks(self) -> dict:
        """Unlock current browser peaks so peak rules can rescan."""
        return self.set_peak_lock(False)

    def load_peak_rules_json(self, filepath: str, lock: bool = None,
                             clear_peaks: bool = True, rescan: bool = False) -> dict:
        """
        Load a Peak Rules JSON export into the live browser.

        Accepts either the UI export shape ``{"rules": [...]}`` or a raw list
        of rule dictionaries.
        """
        with open(filepath, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        rules = payload.get("rules") if isinstance(payload, dict) else payload
        if not isinstance(rules, list):
            raise ValueError("Peak rules JSON must contain a `rules` list or be a list of rules")
        return self.set_peak_rules(rules, lock=lock, clear_peaks=clear_peaks, rescan=rescan)

    def reload_peak_rules_json(self, filepath: str, **kwargs) -> dict:
        """Alias for ``load_peak_rules_json``."""
        return self.load_peak_rules_json(filepath, **kwargs)

    def import_peak_rules_json(self, filepath: str, **kwargs) -> dict:
        """Alias for ``load_peak_rules_json``."""
        return self.load_peak_rules_json(filepath, **kwargs)

    def get_meta(self, chrom: str = None, start: int = None, end: int = None,
                 dataset_id: str = None,
                 read_ids: Optional[List[str]] = None) -> dict:
        """
        Get meta profile (nucleosome and small-footprint occupancy) for a region.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
            read_ids: Optional subset of read IDs to compute the profile over.
                Prefer this over a separate ``filter_reads()`` call — the
                metaprofile is computed locally from the subset and gets its
                own cache entry, avoiding fragile global-filter coupling.

        Returns:
            dict with 'nucleosome_profile' and 'subnuc_profile' lists
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end)}
        if dataset_id:
            params['dataset_id'] = dataset_id
        if read_ids is not None:
            # Comma-separated; the server splits and dedups. Large subsets
            # (>~hundreds of ids) should be paginated — query-string length
            # limits apply. An empty list is sent as an empty value: a
            # selection matching no reads, not "all reads".
            params['read_ids'] = ",".join(str(rid) for rid in read_ids)
        return self._get("/api/meta", params)

    def get_fire(self, chrom: str = None, start: int = None,
                 end: int = None) -> dict:
        """
        Get FIRE peaks and signal for a region.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position

        Returns:
            dict with 'peaks', 'signal', and 'type' keys
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        return self._get("/api/fire", {'chrom': chrom, 'start': int(start), 'end': int(end)})

    def clear_cache(self) -> dict:
        """Clear all server-side read caches to force fresh data loading."""
        return self._post("/api/clear_cache")

    def get_working_set_info(self, chrom: str = None, start: int = None,
                             end: int = None, dataset_id: str = None,
                             spanning: Optional[bool] = None,
                             sample_seed: str = None) -> dict:
        """
        Get info about the working set for a region.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
            spanning: Only count spanning reads
            sample_seed: Optional seed for reproducible backend working-set caps

        Returns:
            dict with working_count, total_spanning, has_clusters, etc.
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        if dataset_id:
            params['dataset_id'] = dataset_id
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        return self._get("/api/working_set_info", params)

    def get_read_info(self, chrom: str = None, start: int = None,
                      end: int = None, spanning: Optional[bool] = None) -> dict:
        """
        Get read count for a region.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only count spanning reads

        Returns:
            dict with 'count'
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        return self._get("/api/reads/info", {
            'chrom': chrom, 'start': int(start), 'end': int(end),
            'spanning': self._spanning_param(spanning)
        })

    # =========================================================================
    # Track Management
    # =========================================================================

    def get_tracks(self) -> List[dict]:
        """
        Get list of loaded orthogonal tracks (bigWig, bigBed, etc.).

        Returns:
            List of track dicts
        """
        data = self._get("/api/tracks")
        # The route answers {"tracks": [...]}; older servers sent the list itself.
        return data.get("tracks", []) if isinstance(data, dict) else list(data or [])

    def get_tracks_batch(self, track_indices: Sequence[int], chrom: str = None,
                         start: int = None, end: int = None, bins: int = 500,
                         annotation_filters: Dict[int, Sequence[str]] = None) -> dict:
        """Fetch multiple signal/annotation track payloads in one request."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region["chrom"], region["start"], region["end"]
        body = {
            "track_indices": [int(idx) for idx in track_indices],
            "chrom": chrom,
            "start": int(start),
            "end": int(end),
            "bins": int(bins),
            "annotation_filters": {
                int(idx): [str(name) for name in names]
                for idx, names in (annotation_filters or {}).items()
                if names
            },
        }
        return self._post("/api/tracks/batch", body)

    def add_track(self, path: str, label: str = None,
                  render_mode: str = None, track_type: str = None,
                  ucsc_genome: str = None, ucsc_track: str = None,
                  filter_names: Optional[Union[str, Sequence[str]]] = None,
                  category: str = None) -> dict:
        """
        Add an orthogonal track (bigWig, bigBed, BED, or UCSC API track).

        Args:
            path: File path or ucsc:// URL
            label: Display label
            render_mode: Rendering mode (e.g. 'signal', 'annotation')
            track_type: Optional explicit track type
            ucsc_genome: Genome ID for UCSC-backed tracks
            ucsc_track: UCSC table/track ID
            filter_names: Optional annotation-name filter to apply immediately
            category: Optional track-browser category label

        Returns:
            dict with success status and track info
        """
        params = {'path': path}
        if label:
            params['label'] = label
        if render_mode:
            params['render_mode'] = render_mode
        if track_type:
            params['track_type'] = track_type
        if ucsc_genome:
            params['ucsc_genome'] = ucsc_genome
        if ucsc_track:
            params['ucsc_track'] = ucsc_track
        names = self._comma_param(filter_names)
        if names:
            params['filter_names'] = names
        if category:
            params['category'] = category
        return self._post("/api/add_track", params=params)

    def export_track(self, track_idx: int, chrom: str, start: int, end: int,
                     format: str = "bedgraph", bins: int = 2000,
                     output_path: str = None) -> bytes:
        """Export one track region as bytes; optionally write to `output_path`."""
        params = {
            'chrom': chrom,
            'start': int(start),
            'end': int(end),
            'format': format,
            'bins': int(bins),
        }
        r = self._get_response(f"/api/tracks/{track_idx}/export", params=params, timeout=60)
        if output_path:
            with open(output_path, 'wb') as fh:
                fh.write(r.content)
        return r.content

    def export_tracks_multi(self, track_indices: List[int], labels: List[str],
                            chrom: str, start: int, end: int,
                            bins: int = 2000,
                            output_path: str = None) -> bytes:
        """Export multiple tracks as TSV bytes; optionally write to `output_path`."""
        body = {
            'track_indices': track_indices,
            'labels': labels,
            'chrom': chrom,
            'start': int(start),
            'end': int(end),
            'bins': int(bins),
        }
        r = self._post_response("/api/tracks/export", data=body, timeout=60)
        if output_path:
            with open(output_path, 'wb') as fh:
                fh.write(r.content)
        return r.content

    def remove_track(self, track_idx: int) -> dict:
        """
        Remove an orthogonal track by index.

        Args:
            track_idx: Index of the track to remove
        """
        return self._delete(f"/api/tracks/{track_idx}")

    # =========================================================================
    # GTF & Genome Management
    # =========================================================================

    def pick_folder(self) -> dict:
        """Open the backend folder picker."""
        return self._get("/api/pick_folder")

    def load_folder(self, path: str) -> dict:
        """Load a folder dataset via the same endpoint used by the UI."""
        return self._post("/api/load_folder", params={'path': path})

    def pick_file(self, file_type: str = "gtf") -> dict:
        """Open the backend file picker for a specific file type."""
        return self._get("/api/pick_file", params={'file_type': file_type})

    def pick_dataset(self) -> dict:
        """Pick one or more dataset files."""
        return self._get("/api/pick_file", params={'file_type': 'dataset', 'multiple': 'true'})

    def pick_any_file(self) -> dict:
        """Pick one or more supported data files."""
        return self._get("/api/pick_file", params={'file_type': 'any', 'multiple': 'true'})

    def pick_overlay_file(self, overlay_type: str = None) -> dict:
        """Pick an overlay file, optionally constrained by overlay type."""
        params = {'file_type': 'overlay'}
        if overlay_type:
            params['overlay_type'] = overlay_type
        return self._get("/api/pick_file", params=params)

    def pick_annotation_file(self) -> dict:
        """Pick an annotation BigBed file."""
        return self._get("/api/pick_file", params={'file_type': 'annotation'})

    def pick_file_primer(self, file_type: str) -> dict:
        """Pick primer-design support files (`fasta` or `blast`)."""
        return self._get("/api/pick_file_primer", params={'file_type': file_type})

    def upload_file(self, file_path: str) -> dict:
        """Upload a local file to the browser process."""
        with open(file_path, 'rb') as fh:
            return self._post_response("/api/files/upload", files={'file': fh}, timeout=60).json()

    def load_gtf(self, path: str) -> dict:
        """
        Load a GTF or GFF3 annotation file.

        Args:
            path: Path to GTF/GFF3 file (plain or gzipped)

        Returns:
            dict with success status and gene_count
        """
        return self._post("/api/load_gtf", params={'path': path})

    def remove_gtf(self) -> dict:
        """Remove loaded GTF annotations."""
        return self._delete("/api/gtf")

    def get_genomes(self) -> List[dict]:
        """
        Get list of available online genomes.

        Returns:
            List of genome dicts with 'id', 'name', 'gtf_label'
        """
        result = self._get("/api/genomes")
        return result.get('genomes', [])

    def load_genome(self, genome_id: str, confirm_large: bool = False, progress=None, *, safety_checkpoint: bool = True) -> dict:
        """
        Load an online genome (remote FASTA + cached GTF).

        Args:
            genome_id: Genome identifier (e.g. 'dm6', 'hg38')
            confirm_large: Go ahead with a download over the warning size. Without
                it such a load answers ``needs_confirmation`` with ``download``
                (url, bytes): when the FASTA is the oversized download, nothing changes;
                when only the annotation is (``fasta_loaded`` True), the genome's
                sequence is loaded and its annotation waits for the confirmed retry
                (the genome is open without genes until then).
            progress: Optional ``progress(status)``, called while the genome downloads with
                :meth:`genome_download_progress`'s answer (stage, item, bytes, total, rate).
                Returning ``False`` cancels the download (the answer then has ``cancelled``).
                Default None: no progress, and the call waits as before.

        Returns:
            dict with success status and details. A loaded genome is added to the
            recent genomes (:meth:`get_recent_genomes`).
        """
        params = {'genome_id': genome_id}
        if confirm_large:
            params['confirm_large'] = 'true'
        receipt = None
        if safety_checkpoint:
            receipt = self._maybe_safety_checkpoint(
                f"Before loading reference {genome_id}",
                reason="before_reference_change",
                wait_for_browser=True,
                timeout=30.0,
                skip_if_empty=True,
            )
        hdrs = self._safety_mutation_headers(receipt)
        try:
            if progress is None:
                if hdrs:
                    return self._post("/api/load_genome", params=params, headers=hdrs)
                return self._post("/api/load_genome", params=params)
            return self._with_download_progress(
                genome_id, progress,
                lambda token: self._post_response(
                    "/api/load_genome",
                    params={**params, "download_token": token},
                    timeout=4 * 3600,
                    **({"headers": hdrs} if hdrs else {}),
                ).json())
        finally:
            self._release_protection_best_effort(receipt)

    def genome_download_progress(self, genome_id: str, token: Optional[str] = None) -> dict:
        """A registry genome's download while a load, an annotation reset, a recent genome's open or a panel
        genome's attachment of it runs: ``state`` (``idle``, ``running``, ``cancelling``, ``finished``), ``stage``
        (``downloading``, ``decompressing``, ``indexing``), ``item`` (``sequence`` / ``genes``), ``bytes``,
        ``total`` (None when the server does not say) and ``rate`` (bytes/s). ``token``: the download of the request
        sent with that ``download_token`` (``idle`` until it starts), never a later one."""
        params = {"genome_id": genome_id}
        if token is not None:
            if not str(token).strip():
                # Omitted, an empty token would name every run of the genome (audit 63 o1): refused.
                raise ValueError("token must be a download_token, not empty")
            params["token"] = str(token)
        return self._get("/api/genome/download_progress", params=params)

    def cancel_genome_download(self, genome_id: str, run: Optional[int] = None, token: Optional[str] = None) -> dict:
        """Stop the genome's running download: the partial file is removed and the pending load or reset answers
        ``cancelled``; the loaded reference and annotation stay. Nothing running: nothing happens. ``run`` (the
        ``run`` of :meth:`genome_download_progress`): only that download, never a later one. Local work only."""
        params: Dict[str, Any] = {"genome_id": genome_id}
        if run is not None:
            params["run"] = int(run)
        if token is not None:
            if not str(token).strip():
                # Omitted, an empty token would name every run of the genome (audit 63 o1): refused.
                raise ValueError("token must be a download_token, not empty")
            params["token"] = str(token)   # the request sent with that download_token: its run, even before it starts
        return self._post("/api/genome/download_cancel", params=params)

    def _with_download_progress(self, genome_id: str, progress, call, poll: float = 0.5):
        """Run the blocking ``call(token)`` in a thread and report the genome's download to ``progress`` until it
        returns (a ``False`` from ``progress`` cancels it). ``token``: this request's ``download_token``; status and
        Cancel name it, so they follow this request's run and never a later run of the genome (audit 63 C-22)."""
        import threading
        import uuid
        box: dict = {}
        token = f"py-{uuid.uuid4().hex[:16]}"

        def run():
            try:
                box["result"] = call(token)
            except BaseException as exc:   # noqa: BLE001 - raised again in the caller's thread
                box["error"] = exc

        worker = threading.Thread(target=run, name=f"fiberbrowser-load-{genome_id}", daemon=True)
        worker.start()
        last = None
        cancelled = False

        def stop():
            # Best effort: a failed Cancel request leaves the server's own timeouts to end the download.
            try:
                self.cancel_genome_download(genome_id, token=token)
            except Exception:   # noqa: BLE001
                pass

        try:
            while True:
                worker.join(poll)
                alive = worker.is_alive()
                try:
                    status = self.genome_download_progress(genome_id, token=token)
                except Exception:   # noqa: BLE001 - progress is optional information
                    status = None
                if alive and status and status.get("state") in ("running", "cancelling") and status != last:
                    last = status
                    if progress(status) is False and not cancelled:
                        cancelled = True
                        self.cancel_genome_download(genome_id, token=token)
                if not alive:
                    break
        except Exception:
            # The callback (or the Cancel request) failed: the load is cancelled and has ended before the error is
            # raised, so it never publishes a reference behind the caller's back.
            stop()
            worker.join()
            raise
        except BaseException:
            # Ctrl-C: ask the server to stop, and give the interrupt back at once.
            stop()
            raise
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def load_fasta(self, path: str, *, safety_checkpoint: bool = True) -> dict:
        """
        Load a reference FASTA file at runtime.

        Args:
            path: Path to FASTA file (must have .fai index)
            safety_checkpoint: When True (default), saves an automatic safety
                checkpoint before replacing the reference (R11-H12).

        Returns:
            dict with success status, path, and number of sequences
        """
        receipt = None
        if safety_checkpoint:
            receipt = self._maybe_safety_checkpoint(
                "Before changing reference FASTA",
                reason="before_reference_change",
                wait_for_browser=True,
                timeout=30.0,
                skip_if_empty=True,
            )
        hdrs = self._safety_mutation_headers(receipt)
        try:
            if hdrs:
                return self._post("/api/load_fasta", params={'path': path}, headers=hdrs)
            return self._post("/api/load_fasta", params={'path': path})
        finally:
            self._release_protection_best_effort(receipt)

    def load_plasmid(self, path: str) -> dict:
        """
        Load a native plasmid/genome map as a supplemental chromosome.

        Supported formats include GenBank, SnapGene, EMBL, FASTA with a
        same-name GFF3/GFF/BED companion, annotation-first GFF3/GFF/BED with a
        same-name FASTA companion, and SBOL RDF/XML/Turtle.

        Args:
            path: Path to the plasmid map, FASTA, or companion annotation file

        Returns:
            dict with success status, reference name, length, circular flag,
            feature_count, and optional warnings
        """
        return self._post("/api/load_plasmid", params={'path': path})

    def load_plasmids(self, paths: list[str]) -> dict:
        """
        Load multiple native plasmid/genome maps as supplemental chromosomes.

        Args:
            paths: Paths to plasmid maps, FASTA files, or companion annotation files

        Returns:
            dict with loaded entries, per-path errors, and loaded count
        """
        return self._post("/api/load_plasmids", data={'paths': list(paths)})

    def set_circular_chrom(self, chrom: str, circular: bool = True) -> dict:
        """
        Mark or unmark a loaded chromosome/reference as circular.

        Args:
            chrom: Chromosome/reference name
            circular: True to mark circular, False to mark linear

        Returns:
            dict with success status, chrom, circular, and size
        """
        return self._post("/api/circular_chrom", params={
            'chrom': chrom,
            'circular': bool(circular),
        })

    def mark_circular_chrom(self, chrom: str) -> dict:
        """Convenience wrapper for set_circular_chrom(chrom, True)."""
        return self.set_circular_chrom(chrom, True)

    def mark_linear_chrom(self, chrom: str) -> dict:
        """Convenience wrapper for set_circular_chrom(chrom, False)."""
        return self.set_circular_chrom(chrom, False)

    def get_sequence(self, chrom: str, start: int, end: int) -> dict:
        """
        Get reference DNA sequence for a region (max 10kb).

        Args:
            chrom: Chromosome
            start: Start position
            end: End position

        Returns:
            dict with 'sequence', 'chrom', 'start', 'end'
        """
        return self._get("/api/sequence", {
            'chrom': chrom, 'start': int(start), 'end': int(end)
        })

    def search_gene(self, query: str) -> dict:
        """
        Search for a gene by name.

        Args:
            query: Gene name or partial name

        Returns:
            dict with 'found', 'chrom', 'start', 'end', 'gene_name'
            (or 'suggestions' if partial match)
        """
        return self._get("/api/gene_search", {'query': query})

    # =========================================================================
    # Overlay Management
    # =========================================================================

    def get_overlays(self) -> List[dict]:
        """
        Get list of loaded modification overlays.

        Returns:
            List of overlay dicts with 'id', 'label', 'path', 'type', 'color'
        """
        result = self._get("/api/overlays")
        return result.get('overlays', [])

    def add_overlay(self, path: str, overlay_type: str = None) -> dict:
        """
        Add a modification overlay from a bigBed file.

        Type is auto-detected from filename (_m6a, _m5c, _footprint, _msp)
        unless explicitly specified. Legacy _msp files are user-facing FIRE.

        Args:
            path: Path to bigBed overlay file or directory
            overlay_type: Override type ('m6a', 'm5c', 'footprint', 'fire'/'msp')

        Returns:
            dict with overlay info
        """
        data = {'path': path}
        if overlay_type:
            data['type'] = overlay_type
        return self._post("/api/overlays/add", data)

    def remove_overlay(self, overlay_id: str) -> dict:
        """
        Remove a modification overlay.

        Args:
            overlay_id: ID of the overlay to remove
        """
        return self._delete(f"/api/overlays/{overlay_id}")

    # =========================================================================
    # Co-Accessibility
    # =========================================================================

    def get_coacc_matrix(self, chrom: str = None, start: int = None,
                         end: int = None, normalization: str = 'oe',
                         bin_size: int = 0, min_coverage: int = 20,
                         dataset_id: str = None,
                         dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                         signal_type: str = 'accessibility',
                         layer: str = None,
                         read_ids: List[str] = None,
                         read_ids_by_dataset: Dict[str, List[str]] = None,
                         sample_seed: str = None,
                         as_dataframe: bool = True) -> Union['np.ndarray', 'pd.DataFrame']:
        """Get co-accessibility matrix as numpy array or pandas DataFrame.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            normalization: 'raw', 'oe', 'oe_distance', or 'correlation'
            bin_size: Bin size in bp (0 = auto)
            min_coverage: Minimum read coverage per bin pair
            dataset_id: Specific dataset ID (default: all)
            dataset_ids: Dataset IDs for combined/cohort matrix
            signal_type: 'accessibility', 'nucleosome', 'small_fp', 'linker', 'all_fp'
            layer: Annotation layer name (e.g. 'fire', 'tf') overriding size heuristics
            read_ids: Optional read IDs to restrict the computation
            read_ids_by_dataset: Optional dataset-scoped read IDs for multi-dataset scopes
            as_dataframe: Return as pandas DataFrame (default: True)

        Returns:
            numpy array or pandas DataFrame with co-accessibility values
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'normalization': normalization, 'bin_size': bin_size,
                  'min_coverage': min_coverage}
        dataset_ids_param = self._comma_param(dataset_ids) or dataset_id
        if dataset_ids_param:
            params['dataset_ids'] = dataset_ids_param
        if signal_type != 'accessibility':
            params['signal_type'] = signal_type
        self._add_layer_param(params, layer)
        self._add_read_scope_params(params, read_ids, read_ids_by_dataset)
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        resp = self._get('/api/coacc/matrix/data', params=params)
        np = _ensure_numpy()
        matrix = np.array([[v if v is not None else float('nan') for v in row]
                           for row in resp['matrix']])
        if as_dataframe:
            pd = _ensure_pandas()
            labels = [f"{resp['chrom']}:{resp['start'] + i * resp['bin_size']}"
                      for i in range(resp['n_bins'])]
            return pd.DataFrame(matrix, index=labels, columns=labels)
        return matrix

    def get_coacc_matrix_data(self, chrom: str, start: int, end: int,
                              bin_size: int = None,
                              dataset_ids: List[str] = None,
                              normalization: str = None,
                              min_coverage: int = None,
                              read_ids: List[str] = None,
                              read_ids_by_dataset: Dict[str, List[str]] = None,
                              signal_type: str = None,
                              layer: str = None,
                              sample_seed: str = None) -> dict:
        """Frontend-name wrapper returning the raw co-accessibility response."""
        params = {'chrom': chrom, 'start': int(start), 'end': int(end)}
        if bin_size is not None:
            params['bin_size'] = int(bin_size)
        dataset_ids_param = self._comma_param(dataset_ids)
        if dataset_ids_param:
            params['dataset_ids'] = dataset_ids_param
        if normalization:
            params['normalization'] = normalization
        if min_coverage is not None:
            params['min_coverage'] = int(min_coverage)
        self._add_read_scope_params(params, read_ids, read_ids_by_dataset)
        if signal_type and signal_type != 'accessibility':
            params['signal_type'] = signal_type
        self._add_layer_param(params, layer)
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        return self._get('/api/coacc/matrix/data', params=params)

    def get_coacc_slice(self, position: int, chrom: str = None,
                        start: int = None, end: int = None,
                        normalization: str = 'oe', bin_size: int = 0,
                        min_coverage: int = 20,
                        dataset_id: str = None,
                        dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                        signal_type: str = 'accessibility',
                        layer: str = None,
                        read_ids: List[str] = None,
                        read_ids_by_dataset: Dict[str, List[str]] = None,
                        sample_seed: str = None) -> dict:
        """Get 1D co-accessibility profile from a viewpoint position (virtual 4C).

        Args:
            position: Genomic position of viewpoint
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            normalization: Normalization method
            bin_size: Bin size in bp (0 = auto)
            min_coverage: Minimum coverage threshold
            dataset_id: Specific dataset ID (default: all)
            dataset_ids: Dataset IDs for combined/cohort profile
            signal_type: Signal source for bin accessibility
            layer: Annotation layer name (e.g. 'fire', 'tf') overriding size heuristics
            read_ids: Optional read IDs to restrict the computation
            read_ids_by_dataset: Optional dataset-scoped read IDs for multi-dataset scopes

        Returns:
            dict with 'profile', 'coverage', 'bin_size', 'n_bins',
            'viewpoint_bin', 'viewpoint_start', 'viewpoint_end'
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'position': int(position), 'normalization': normalization,
                  'bin_size': bin_size, 'min_coverage': min_coverage}
        dataset_ids_param = self._comma_param(dataset_ids) or dataset_id
        if dataset_ids_param:
            params['dataset_ids'] = dataset_ids_param
        if signal_type != 'accessibility':
            params['signal_type'] = signal_type
        self._add_layer_param(params, layer)
        self._add_read_scope_params(params, read_ids, read_ids_by_dataset)
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        return self._get('/api/coacc/slice', params=params)

    def get_coacc_arcs(self, chrom: str = None, start: int = None,
                       end: int = None, threshold: float = 1.5,
                       normalization: str = 'oe', bin_size: int = 0,
                       min_coverage: int = 20, max_arcs: int = 200,
                       dataset_id: str = None,
                       dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                       signal_type: str = 'accessibility',
                       layer: str = None,
                       read_ids: List[str] = None,
                       read_ids_by_dataset: Dict[str, List[str]] = None,
                       min_distance: int = 2,
                       sample_seed: str = None,
                       as_dataframe: bool = True) -> Union['pd.DataFrame', dict]:
        """Get top co-accessible pairs as arcs.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            threshold: Minimum value to include
            normalization: Normalization method
            bin_size: Bin size in bp (0 = auto)
            min_coverage: Minimum coverage threshold
            max_arcs: Maximum number of arcs to return
            dataset_id: Specific dataset ID (default: all)
            dataset_ids: Dataset IDs for combined/cohort arcs
            signal_type: Signal source for bin accessibility
            layer: Annotation layer name (e.g. 'fire', 'tf') overriding size heuristics
            read_ids: Optional read IDs to restrict the computation
            read_ids_by_dataset: Optional dataset-scoped read IDs for multi-dataset scopes
            min_distance: Minimum bin distance between arc endpoints
            as_dataframe: Return arcs as pandas DataFrame (default: True)

        Returns:
            DataFrame or dict with arcs (start, end, strength, coverage)
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'threshold': threshold, 'normalization': normalization,
                  'bin_size': bin_size, 'min_coverage': min_coverage,
                  'max_arcs': max_arcs, 'min_distance': min_distance}
        dataset_ids_param = self._comma_param(dataset_ids) or dataset_id
        if dataset_ids_param:
            params['dataset_ids'] = dataset_ids_param
        if signal_type != 'accessibility':
            params['signal_type'] = signal_type
        self._add_layer_param(params, layer)
        self._add_read_scope_params(params, read_ids, read_ids_by_dataset)
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        resp = self._get('/api/coacc/arcs', params=params)
        if as_dataframe:
            pd = _ensure_pandas()
            arcs = resp.get('arcs', [])
            if not arcs:
                return pd.DataFrame(columns=['start', 'end', 'strength', 'coverage'])
            return pd.DataFrame(arcs)
        return resp

    def get_coacc_matrix_png(self, chrom: str = None, start: int = None,
                             end: int = None,
                             dataset_id: str = None,
                             dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                             normalization: str = 'oe',
                             scaling: str = 'linear',
                             colormap: str = 'fall',
                             vmin: float = None,
                             vmax: float = None,
                             bin_size: int = 0,
                             min_coverage: int = 20,
                             signal_type: str = 'accessibility',
                             layer: str = None,
                             read_ids: List[str] = None,
                             read_ids_by_dataset: Dict[str, List[str]] = None,
                             sample_seed: str = None,
                             output_path: str = None) -> bytes:
        """Return the co-accessibility matrix PNG used by the browser panel."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {
            'chrom': chrom,
            'start': int(start),
            'end': int(end),
            'normalization': normalization,
            'scaling': scaling,
            'colormap': colormap,
            'bin_size': int(bin_size),
            'min_coverage': int(min_coverage),
        }
        dataset_ids_param = self._comma_param(dataset_ids) or dataset_id
        if dataset_ids_param:
            params['dataset_ids'] = dataset_ids_param
        if vmin is not None:
            params['vmin'] = float(vmin)
        if vmax is not None:
            params['vmax'] = float(vmax)
        if signal_type != 'accessibility':
            params['signal_type'] = signal_type
        self._add_layer_param(params, layer)
        self._add_read_scope_params(params, read_ids, read_ids_by_dataset)
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        content = self._get_bytes('/api/coacc/matrix/image', params=params)
        if output_path:
            with open(output_path, 'wb') as handle:
                handle.write(content)
        return content

    def save_coacc_matrix_png(self, filepath: str, **kwargs) -> str:
        """Save the co-accessibility matrix PNG and return ``filepath``."""
        self.get_coacc_matrix_png(output_path=filepath, **kwargs)
        return filepath

    def get_coacc_strip_png(self, chrom: str = None, start: int = None,
                            end: int = None,
                            width: int = 800,
                            height: int = 120,
                            dataset_id: str = None,
                            dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                            normalization: str = 'oe',
                            scaling: str = 'linear',
                            colormap: str = 'fall',
                            bin_size: int = 0,
                            min_coverage: int = 20,
                            signal_type: str = 'accessibility',
                            layer: str = None,
                            read_ids: List[str] = None,
                            read_ids_by_dataset: Dict[str, List[str]] = None,
                            sample_seed: str = None,
                            output_path: str = None) -> bytes:
        """Return the compact triangular co-accessibility strip PNG used by the track."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {
            'chrom': chrom,
            'start': int(start),
            'end': int(end),
            'width': int(width),
            'height': int(height),
            'normalization': normalization,
            'scaling': scaling,
            'colormap': colormap,
            'bin_size': int(bin_size),
            'min_coverage': int(min_coverage),
        }
        dataset_ids_param = self._comma_param(dataset_ids) or dataset_id
        if dataset_ids_param:
            params['dataset_ids'] = dataset_ids_param
        if signal_type != 'accessibility':
            params['signal_type'] = signal_type
        self._add_layer_param(params, layer)
        self._add_read_scope_params(params, read_ids, read_ids_by_dataset)
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        content = self._get_bytes('/api/coacc/strip', params=params)
        if output_path:
            with open(output_path, 'wb') as handle:
                handle.write(content)
        return content

    def save_coacc_strip_png(self, filepath: str, **kwargs) -> str:
        """Save the co-accessibility track strip PNG and return ``filepath``."""
        self.get_coacc_strip_png(output_path=filepath, **kwargs)
        return filepath

    # UI/API wording aliases for byte-returning helpers.
    get_coacc_matrix_image = get_coacc_matrix_png
    get_coacc_strip_image = get_coacc_strip_png

    # =========================================================================
    # Analysis Methods
    # =========================================================================

    def scan_peaks(self, chrom: str = None, start: int = None, end: int = None,
                   dataset_id: str = None, dataset_ids: Union[str, Sequence[str]] = None,
                   spanning: Optional[bool] = None, signal_source: str = None,
                   read_ids: Optional[Sequence[str]] = None,
                   read_ids_by_dataset: Optional[Dict[str, Sequence[str]]] = None,
                   sample_seed: str = None, return_signal: bool = False,
                   **kwargs) -> dict:
        """
        Scan for peaks using multi-threshold detection.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            dataset_id: Legacy single dataset ID query param
            dataset_ids: Explicit dataset scope for multi-dataset scans
            spanning: Only use spanning reads
            signal_source: Signal to scan (default 'accessibility'). One of:
                           'accessibility' — coverage of sub-90bp footprints
                           'fire' — fraction of reads with a FIRE interval
                           'tf_density' — fraction of footprints in 20-65bp TF range
                           'tf_layer' / 'nuc_layer' — v3 per-layer intervals
                           'msp' — legacy alias for FIRE
                           'm6a' / 'm5c' / 'deam' — per-base modification density
                           'layer:<name>' — any interval layer (e.g. 'layer:ctcf')
            read_ids: Optional legacy read ID scope
            read_ids_by_dataset: Optional dataset-scoped read IDs to match browser UI scope
            sample_seed: Optional reproducibility seed for backend sampling
            return_signal: Include the binned signal arrays in the response
            **kwargs: Additional ScanPeaksRequest fields (min_width, min_reads,
                      smooth_width, threshold_strong, threshold_medium,
                      max_peak_width (default 2000 bp; wider calls are the
                      view's background and come back as 'broad_peaks';
                      0 = no limit), etc.)

        Returns:
            dict with 'peaks', 'layer_info', 'n_reads'
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        if dataset_id:
            params['dataset_id'] = dataset_id
        data = dict(kwargs) if kwargs else {}
        # The call rule in its one canonical form (Codex r3 M9): hide_uncalled=False is All reads (-1) here too.
        if data.get('min_footprints') is not None or data.get('hide_uncalled') is not None:
            m, hide = self._call_rule(data.pop('min_footprints', None), data.pop('hide_uncalled', None))
            params['min_footprints'] = int(m)
            params['hide_uncalled'] = str(hide).lower()
        # The read filters are query parameters (the request's read policy), never ScanPeaksRequest fields: a
        # min_footprints=... given here was silently dropped before (audit 63 B-H11).
        for key in ('min_footprints', 'hide_uncalled', 'min_fp_quality', 'include_duplicates', 'include_qcfail'):
            if key in data:
                value = data.pop(key)
                if value is not None:
                    params[key] = str(value).lower() if isinstance(value, bool) else int(value)
        if 'signal_filters' in data:
            value = data.pop('signal_filters')
            if value is not None:
                # An explicit {} clears the client's signal filters for this call (Codex r2 M2).
                params['signal_filters'] = json.dumps({k: True for k, v in dict(value).items() if v}, sort_keys=True)
        if signal_source:
            data['signal_source'] = signal_source
        ds_list = self._list_param(dataset_ids)
        if ds_list is not None:
            data['dataset_ids'] = ds_list
        if read_ids is not None:
            data['read_ids'] = [str(read_id) for read_id in read_ids]
        if read_ids_by_dataset is not None:
            data['read_ids_by_dataset'] = {
                str(dataset_id): [str(read_id) for read_id in scoped_read_ids]
                for dataset_id, scoped_read_ids in read_ids_by_dataset.items()
            }
        if sample_seed:
            data['sample_seed'] = str(sample_seed)
        if return_signal:
            data['return_signal'] = True
        return self._post("/api/scan_peaks", data=data, params=params)

    def cluster(self, peak_indices: List[int], k: int = 5,
                chrom: str = None, start: int = None, end: int = None,
                spanning: Optional[bool] = None, dataset_id: str = None,
                filter_mode: str = "either",
                min_footprints: Optional[int] = None,
                sample_seed: str = None,
                hide_uncalled: Optional[bool] = None,
                safety_checkpoint: bool = True) -> dict:
        """
        Cluster reads for a single dataset using k-means.

        Args:
            peak_indices: Indices of peaks to use for clustering
            k: Number of clusters (default: 5)
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only use spanning reads
            dataset_id: Dataset ID (default: browser's first/current dataset)
            fit_only: the fit's labels, without those a live Fill from all reads pass added
            min_footprints: Min footprints per read, as the browser's control: reads with
                fewer footprint calls are not clustered (default 5, the browser's; 0: every
                called read; -1: all reads, including uncalled)
            hide_uncalled: False keeps reads without footprint calls (default:
                the client's read policy)
            safety_checkpoint: If True (default), create an automatic safety checkpoint
                before replacing clustering state on a populated workspace (R12-H11).

        Returns:
            dict with 'assignments', 'cluster_counts', 'filtered_read_ids'
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        # The call rule: the call's, the client's read policy, else the browser's 5 (Codex r2 M2: one canonical form).
        min_footprints, hide = self._call_rule(min_footprints, hide_uncalled)
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning),
                  'min_footprints': int(min_footprints)}
        if not hide or hide_uncalled is not None:      # (hidden, unasked: every route's default)
            params['hide_uncalled'] = str(hide).lower()
        if dataset_id:
            params['dataset_id'] = dataset_id
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        receipt = (
            self._maybe_safety_checkpoint(
                f"Before clustering {dataset_id or 'dataset'}",
                reason="before_cluster",
                skip_if_empty=True,
            )
            if safety_checkpoint
            else None
        )
        try:
            hdrs = self._safety_mutation_headers(receipt)
            post_kw: dict = {
                'data': {'peak_indices': peak_indices, 'k': k, 'filter_mode': filter_mode},
                'params': params,
            }
            if hdrs:
                post_kw['headers'] = hdrs
            return self._post("/api/cluster", **post_kw)
        finally:
            self._release_protection_best_effort(receipt)

    def cluster_reads(self, chrom: str, start: int, end: int,
                      peak_indices: List[int], k: int,
                      filter_mode: str = "either", spanning: Optional[bool] = None,
                      dataset_id: str = None,
                      sample_seed: str = None,
                      safety_checkpoint: bool = True) -> dict:
        """Alias matching the frontend `clusterReads` helper."""
        return self.cluster(
            peak_indices=peak_indices,
            k=k,
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            dataset_id=dataset_id,
            filter_mode=filter_mode,
            sample_seed=sample_seed,
            safety_checkpoint=safety_checkpoint,
        )

    @staticmethod
    def make_peaks(regions: list, mode: str = 'accessibility') -> List[dict]:
        """Create peak region dicts for clustering from simple coordinate tuples.

        Args:
            regions: List of (start, end) tuples, or (start, end, mode) tuples,
                or dicts with 'start'/'end' keys. Coordinates are absolute genomic.
            mode: Default peak mode. Accepted values:
                'accessibility' — primary-interval short footprints
                'fire' — FIRE coverage (aliases legacy internal MSP/as-al intervals)
                'tf' / 'tf_layer' — v3 TF-layer intervals (falls back to size)
                'nuc' / 'nuc_layer' — v3 nucleosome-layer intervals
                'msp' — legacy alias for FIRE intervals
                'modification' / 'mod' / 'm6a' — m6A presence (methyl_m6a)
                'm5c' — 5mC presence (methyl_m5c)
                'deam' — deamination presence (deam positions)
                '<custom>' — any named layer from dataset.available_layers

        Returns:
            List of peak region dicts suitable for cluster_all(peak_regions=...)

        Example::

            # Define 3 peak regions manually
            peaks = b.make_peaks([(1000, 1500), (2000, 2800), (3500, 4000)])
            result = b.cluster_all(peak_regions=peaks, k=5, method='kmeans')

            # Or with per-peak modes
            peaks = b.make_peaks([
                (1000, 1500, 'accessibility'),
                (2000, 2800, 'tf'),
            ])
        """
        out = []
        for r in regions:
            if isinstance(r, dict):
                d = {'start': r['start'], 'end': r['end'],
                     'mode': r.get('mode', mode)}
            elif isinstance(r, (list, tuple)):
                d = {'start': int(r[0]), 'end': int(r[1]),
                     'mode': r[2] if len(r) > 2 else mode}
            else:
                continue
            out.append(d)
        return out

    def scan_and_cluster(self, k: int = 5, method: str = 'kmeans',
                         signal_source: str = 'accessibility',
                         min_layer: int = 0, max_layer: int = None,
                         chrom: str = None, start: int = None, end: int = None,
                         spanning: Optional[bool] = None, dataset_ids: List[str] = None,
                         **kwargs) -> dict:
        """Convenience: scan peaks + cluster in one call.

        Scans for peaks, selects peaks at or above min_layer, then clusters.

        Args:
            k: Number of clusters
            method: Clustering method ('kmeans', 'combinatorial', 'hdbscan', etc.)
            signal_source: Signal for peak scanning. See scan_peaks() for the
                full list — includes 'm6a', 'm5c', 'deam' for modification
                density, plus 'fire', 'tf_layer', and 'nuc_layer' for layer
                scans. Legacy 'msp' is accepted as a FIRE alias.
            min_layer: Minimum peak layer to include (0=strongest, 3=weakest)
            max_layer: Maximum peak layer (None=all)
            **kwargs: Additional params forwarded to cluster_all

        Returns:
            dict with 'peaks' (detected), 'cluster_result' (assignments),
            'peak_regions' (the regions used for clustering)

        Example::

            # One-call scan + cluster
            result = b.scan_and_cluster(k=8, method='kmeans')
            print(f"Found {len(result['peaks'])} peaks, clustered into {k} groups")

            # Use only strong peaks (layer 0)
            result = b.scan_and_cluster(k=5, min_layer=0, max_layer=0)
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']

        # Keep scan and cluster sampling aligned when callers provide the
        # global reproducibility seed through kwargs.
        scan_kwargs = {}
        if kwargs.get('sample_seed'):
            scan_kwargs['sample_seed'] = kwargs['sample_seed']
        scan = self.scan_peaks(chrom=chrom, start=start, end=end,
                               dataset_ids=dataset_ids,
                               signal_source=signal_source, spanning=spanning,
                               **scan_kwargs)
        peaks = scan.get('peaks', [])

        # Filter by layer
        if max_layer is not None:
            peaks = [p for p in peaks if min_layer <= p.get('layer', 0) <= max_layer]
        else:
            peaks = [p for p in peaks if p.get('layer', 0) >= min_layer]

        if not peaks:
            return {'peaks': [], 'cluster_result': None, 'peak_regions': []}

        # Build peak regions (absolute coords), clustering on the feature the
        # scan measured (the TF-density scan's feature is the 'tf' mode).
        feature_mode = {'tf_density': 'tf'}.get(signal_source, signal_source)
        peak_regions = [
            {'start': p['start'], 'end': p['end'], 'mode': feature_mode}
            for p in peaks
        ]

        # Cluster
        cluster_result = self.cluster_all(
            peak_regions=peak_regions, k=k, method=method,
            chrom=chrom, start=start, end=end,
            spanning=spanning, dataset_ids=dataset_ids, **kwargs
        )

        return {
            'peaks': peaks,
            'peak_regions': peak_regions,
            'cluster_result': cluster_result,
        }

    def cluster_all(self, peak_regions: List[dict] = None, k: int = 5,
                    method: str = 'combinatorial', dataset_ids: List[str] = None,
                    chrom: str = None, start: int = None, end: int = None,
                    spanning: Optional[bool] = None, **kwargs) -> dict:
        """
        Cluster reads across multiple datasets.

        Args:
            peak_regions: List of peak dicts with 'start', 'end', 'mode' keys.
                          Coordinates are absolute genomic positions.
            k: Number of clusters (default: 5)
            method: Clustering method ('combinatorial', 'kmeans', 'hdbscan',
                    'graph', etc.). 'graph' finds communities of the t-SNE
                    neighbourhood graph (the number of clusters follows from
                    the data; pass resolution=, default 1.0, higher = more).
            dataset_ids: List of dataset IDs (default: all)
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only use spanning reads
            **kwargs: Additional ClusterAllRequest fields
                      (sample_seed, subnucleosomal_threshold, accessibility_threshold, etc.)

        Returns:
            dict with 'results' keyed by dataset_id
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        data = {'k': k, 'method': method}
        if peak_regions:
            data['peak_regions'] = peak_regions
        if dataset_ids:
            data['dataset_ids'] = dataset_ids
        if 'cluster_feature_rules' not in kwargs:
            rules = self._cluster_feature_rules_for_regions(peak_regions or [])
            if rules:
                data['cluster_feature_rules'] = rules
        data.update(kwargs)
        safety_checkpoint = bool(data.pop("safety_checkpoint", True))
        receipt = None
        if safety_checkpoint:
            receipt = self._maybe_safety_checkpoint(
                "Before replacing clustering",
                reason="before_cluster",
                wait_for_browser=True,
                timeout=30.0,
                skip_if_empty=True,
            )
        hdrs = self._safety_mutation_headers(receipt)
        try:
            if hdrs:
                return self._post("/api/cluster_all", data=data, params=params, headers=hdrs)
            return self._post("/api/cluster_all", data=data, params=params)
        finally:
            self._release_protection_best_effort(receipt)

    def cluster_all_reads(self, chrom: str, start: int, end: int,
                          peak_regions: List[dict], k: int, spanning: bool,
                          dataset_ids: List[str], method: str = "kmeans",
                          read_ids: Dict[str, List[str]] = None,
                          max_reads: int = None,
                          subnucleosomal_threshold: int = 90,
                          accessibility_threshold: float = 0.5,
                          extra_chroms: List[str] = None,
                          sample_seed: str = None,
                          cluster_feature_rules: Sequence[dict] = None) -> dict:
        """Alias matching the frontend `clusterAllReads` helper."""
        kwargs = {
            'subnucleosomal_threshold': subnucleosomal_threshold,
            'accessibility_threshold': accessibility_threshold,
        }
        if read_ids:
            kwargs['read_ids'] = read_ids
        if max_reads is not None:
            kwargs['max_reads'] = int(max_reads)
        if sample_seed:
            kwargs['sample_seed'] = str(sample_seed)
        if extra_chroms:
            kwargs['extra_chroms'] = extra_chroms
        rules = self._cluster_feature_rules_for_regions(peak_regions, cluster_feature_rules)
        if rules:
            kwargs['cluster_feature_rules'] = rules
        return self.cluster_all(
            peak_regions=peak_regions,
            k=k,
            method=method,
            dataset_ids=dataset_ids,
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            **kwargs,
        )

    @staticmethod
    def _dict_get(mapping: dict, *keys: str, default=None):
        for key in keys:
            if isinstance(mapping, dict) and key in mapping:
                return mapping.get(key)
        return default

    @staticmethod
    def _chroms_match(a: Any, b: Any) -> bool:
        if not a or not b:
            return True
        aa = str(a).strip().lower()
        bb = str(b).strip().lower()
        if aa.startswith("chr"):
            aa = aa[3:]
        if bb.startswith("chr"):
            bb = bb[3:]
        return aa == bb

    @staticmethod
    def _clip_region_to_viewport(region_start: int, region_end: int,
                                 viewport_start: int, viewport_end: int) -> Optional[Tuple[int, int]]:
        left = max(int(viewport_start), int(round(region_start)))
        right = min(int(viewport_end), int(round(region_end)))
        if right <= left:
            return None
        return left, right

    @classmethod
    def _peak_passes_rule_scope(cls, peak: dict, scope: dict, chrom: str) -> bool:
        if not cls._chroms_match(peak.get("chrom"), chrom):
            return False
        level_min = scope.get("peakLevelMin", scope.get("peak_level_min"))
        level_max = scope.get("peakLevelMax", scope.get("peak_level_max"))
        if level_min is None and level_max is None:
            return True
        try:
            level = int(peak.get("layer"))
        except (TypeError, ValueError):
            return False
        if level_min is not None and level < int(level_min):
            return False
        if level_max is not None and level > int(level_max):
            return False
        return True

    @staticmethod
    def _gene_segments(gene: dict, part: str) -> List[Tuple[int, int]]:
        start = int(gene.get("start", 0))
        end = int(gene.get("end", start))
        if part == "tss":
            tss = end if gene.get("strand") == "-" else start
            return [(max(0, tss - 250), tss + 250)]
        exons = gene.get("exons") or []
        if part == "exon" and exons:
            return [(int(exon["start"]), int(exon["end"])) for exon in exons if "start" in exon and "end" in exon]
        if part == "intron":
            # Fewer than two exons: no introns (not the whole gene), as in the browser.
            sorted_exons = sorted(exons, key=lambda exon: int(exon.get("start", 0)))
            introns = []
            for left, right in zip(sorted_exons, sorted_exons[1:]):
                intron_start = int(left.get("end", 0))
                intron_end = int(right.get("start", 0))
                if intron_end > intron_start:
                    introns.append((intron_start, intron_end))
            return introns
        return [(start, end)]

    def _analysis_rule_context(self, chrom: str, start: int, end: int,
                               peaks: Optional[Sequence[dict]] = None,
                               selected_peaks: Optional[Sequence[int]] = None,
                               selected_genes: Optional[Sequence[dict]] = None,
                               peak_modes: Optional[dict] = None) -> dict:
        state = {}
        if peaks is None or selected_peaks is None or selected_genes is None or peak_modes is None:
            try:
                state = self.get_analysis_state()
            except Exception:
                state = {}

        resolved_peaks: List[dict] = list(peaks or [])
        if peaks is None:
            for rule_peaks in (state.get("peaks_by_rule") or {}).values():
                resolved_peaks.extend(list(rule_peaks or []))
            if not resolved_peaks:
                try:
                    resolved_peaks = list(self.get_peaks(selected_only=False, as_dataframe=False) or [])
                except Exception:
                    resolved_peaks = []

        return {
            "peaks": resolved_peaks,
            "selected_peaks": set(int(idx) for idx in (selected_peaks if selected_peaks is not None else state.get("selected_peaks", [])) or []),
            "selected_genes": list(selected_genes if selected_genes is not None else state.get("selected_genes", []) or []),
            "peak_modes": dict(peak_modes if peak_modes is not None else state.get("peak_modes", {}) or {}),
            "chrom": chrom,
            "start": int(start),
            "end": int(end),
        }

    def _resolve_gene_for_analysis_rule(self, scope: dict, context: dict) -> Optional[dict]:
        gene_id = self._dict_get(scope, "geneId", "gene_id")
        gene_name = self._dict_get(scope, "geneName", "gene_name")
        selected_genes = context.get("selected_genes") or []
        if gene_id:
            for gene in selected_genes:
                if str(gene.get("id")) == str(gene_id):
                    return gene
        if gene_name:
            for gene in selected_genes:
                if str(gene.get("name", "")).lower() == str(gene_name).lower():
                    return gene
        # The first selected gene stands in only when the scope names no gene;
        # a named gene is that gene or nothing.
        if not gene_id and not gene_name:
            return selected_genes[0] if selected_genes else None
        if gene_id or gene_name:
            for gene in self.get_genes(context["chrom"], context["start"], context["end"]):
                if gene_id and str(gene.get("id")) == str(gene_id):
                    return gene
                if gene_name and str(gene.get("name", "")).lower() == str(gene_name).lower():
                    return gene
        return None

    def resolve_analysis_rule_windows(self, rule: dict, chrom: str = None,
                                      start: int = None, end: int = None,
                                      peaks: Optional[Sequence[dict]] = None,
                                      selected_peaks: Optional[Sequence[int]] = None,
                                      selected_genes: Optional[Sequence[dict]] = None,
                                      peak_modes: Optional[dict] = None) -> List[List[int]]:
        """Resolve a UI Analysis Rule scope to absolute genomic windows."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region["chrom"], region["start"], region["end"]
        scope = dict((rule or {}).get("scope") or {})
        kind = scope.get("kind", "selectedPeaks")
        context = self._analysis_rule_context(chrom, start, end, peaks, selected_peaks, selected_genes, peak_modes)

        if kind == "currentWindow":
            return [[int(start), int(end)]] if int(end) > int(start) else []
        if kind == "customRegion":
            region = scope.get("region") or {}
            if not self._chroms_match(region.get("chrom"), chrom):
                return []
            clipped = self._clip_region_to_viewport(region.get("start", 0), region.get("end", 0), start, end)
            return [[clipped[0], clipped[1]]] if clipped else []
        if kind in {"gene", "transcript"}:
            gene = self._resolve_gene_for_analysis_rule(scope, context)
            if not gene or not self._chroms_match(gene.get("chrom"), chrom):
                return []
            part = scope.get("genePart", scope.get("gene_part", "full")) or "full"
            windows = []
            for seg_start, seg_end in self._gene_segments(gene, part):
                clipped = self._clip_region_to_viewport(seg_start, seg_end, start, end)
                if clipped:
                    windows.append([clipped[0], clipped[1]])
            return windows

        selected = context["selected_peaks"]
        windows = []
        for peak in context["peaks"]:
            if kind != "allPeaks" and int(peak.get("index", -1)) not in selected:
                continue
            if not self._peak_passes_rule_scope(peak, scope, chrom):
                continue
            windows.append([int(peak["start"]), int(peak["end"])])
        return windows

    def resolve_cluster_feature_rule_regions(self, rule: dict, chrom: str = None,
                                             start: int = None, end: int = None,
                                             peaks: Optional[Sequence[dict]] = None,
                                             selected_peaks: Optional[Sequence[int]] = None,
                                             selected_genes: Optional[Sequence[dict]] = None,
                                             peak_modes: Optional[dict] = None) -> List[dict]:
        """Resolve a Cluster Analysis Rule to ``cluster_all`` peak regions."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region["chrom"], region["start"], region["end"]
        mode = f"cluster_rule:{rule.get('id')}" if rule and rule.get("id") else "accessibility"
        windows = self.resolve_analysis_rule_windows(
            rule,
            chrom=chrom,
            start=start,
            end=end,
            peaks=peaks,
            selected_peaks=selected_peaks,
            selected_genes=selected_genes,
            peak_modes=peak_modes,
        )
        return [{"start": window[0], "end": window[1], "mode": mode} for window in windows]

    def _cluster_feature_rules_for_regions(self, peak_regions: Sequence[dict],
                                           cluster_feature_rules: Sequence[dict] = None) -> List[dict]:
        if cluster_feature_rules is not None:
            return list(cluster_feature_rules)
        if not any(str((region or {}).get("mode", "")).startswith("cluster_rule:") for region in (peak_regions or [])):
            return []
        try:
            return list(self.get_analysis_rules().get("cluster_feature_rules", []) or [])
        except Exception:
            return []

    @classmethod
    def _analysis_rule_first_term(cls, rule: dict) -> dict:
        terms = (rule or {}).get("terms") or []
        return terms[0] if terms and isinstance(terms[0], dict) else {}

    @classmethod
    def _analysis_rule_layer(cls, term: dict) -> Optional[str]:
        source = term.get("source", "layer")
        if source == "label_rule":
            targets = cls._dict_get(term.get("rule") or {}, "targetLayers", "target_layers", default=[]) or []
            return targets[0] if len(targets) == 1 else None
        if source == "footprint_group":
            return (term.get("group") or {}).get("layer")
        return term.get("layer")

    @classmethod
    def _analysis_rule_payload_from_term(cls, term: dict) -> dict:
        source = term.get("source", "layer")
        base = term.get("rule") if source == "label_rule" else term.get("group") if source == "footprint_group" else term
        base = base or term
        size_min = cls._dict_get(base, "sizeMin", "size_min", default=cls._dict_get(term, "sizeMin", "size_min", default=0))
        size_max = cls._dict_get(base, "sizeMax", "size_max", default=cls._dict_get(term, "sizeMax", "size_max"))
        gates = cls._dict_get(base, "qualityGates", "quality_gates",
                              default=cls._dict_get(term, "qualityGates", "quality_gates", default=None))
        return {
            "size_min": max(0, float(size_min or 0)),
            "size_max": None if size_max is None else max(0, float(size_max or 0)),
            "conditions": list(base.get("conditions") or term.get("conditions") or []),
            "quality_gates": cls._quality_gates_payload(gates),
        }

    @classmethod
    def _quality_gates_payload(cls, gates) -> List[dict]:
        """A rule's quality gates as the sort/filter API takes them (as the browser sends them)."""
        payload = []
        for gate in gates or []:
            if not isinstance(gate, dict):
                continue
            name = cls._dict_get(gate, "qualityName", "quality_name")
            if not name:
                continue
            max_value = cls._dict_get(gate, "maxValue", "max_value")
            payload.append({
                "quality_name": str(name),
                "min_value": float(cls._dict_get(gate, "minValue", "min_value", default=0) or 0),
                "max_value": None if max_value is None else float(max_value),
            })
        return payload

    @classmethod
    def _analysis_sort_backend_mode(cls, metric: str) -> str:
        if metric == "rate":
            return "fp_rate"
        if metric in {"occupancy", "accessibility"}:
            return metric
        return "rule"

    @classmethod
    def _analysis_rule_transcription_state(cls, term: dict) -> Optional[str]:
        if term.get("source") != "transcription_state":
            return None
        state = term.get("transcriptionState", term.get("transcription_state", "elongating"))
        if state == "hyperburst":
            raise ValueError(
                "The 'hyperburst' transcription state has been removed; "
                "use 'pause', 'pic' or 'elongating'"
            )
        return state if state in {"pause", "pic", "elongating"} else "elongating"

    def _analysis_rule_gene_ids(self, rule: dict, selected_genes: Optional[Sequence[dict]] = None) -> List[str]:
        scope = dict((rule or {}).get("scope") or {})
        gene_id = self._dict_get(scope, "geneId", "gene_id")
        if gene_id:
            return [str(gene_id)]
        genes = list(selected_genes if selected_genes is not None else self.get_analysis_state().get("selected_genes", []) or [])
        return [str(gene.get("id")) for gene in genes if gene.get("id")]

    def _analysis_rule_peak_windows(self, chrom: str, start: int, end: int,
                                    peaks: Optional[Sequence[dict]] = None) -> List[List[int]]:
        if peaks is None:
            peaks = self._analysis_rule_context(chrom, start, end).get("peaks", [])
        return [
            [int(peak["start"]), int(peak["end"])]
            for peak in peaks or []
            if "start" in peak and "end" in peak and self._chroms_match(peak.get("chrom"), chrom)
        ]

    def sort_reads(self, sort_by: str = 'fp_count', chrom: str = None,
                   start: int = None, end: int = None,
                   spanning: Optional[bool] = None, warm: bool = False, **kwargs) -> dict:
        """
        Sort reads/clusters by a metric.

        Args:
            sort_by: Sort mode ('fp_count', 'fp_rate', 'accessibility',
                     'similarity', 'rule')
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only use spanning reads
            **kwargs: Additional SortReadsRequest fields (dataset_ids, rule,
                      descending, linked, peak_regions, selected_peak_windows,
                      read_ids, cluster_assignments; sort_by='projection':
                      projection={'peak_regions', 'cluster_assignments',
                      'map_read_ids', ...}, map_read_ids laying the map out
                      from those reads, e.g. the fit's members after a refill)
            warm: Only fill the server's caches for this exact request (as the
                  browser does once a refill pass lands): it runs behind every
                  other request and answers {'warmed': True}, no results; the
                  same call without warm then answers from those caches.

        Returns:
            dict with 'results' keyed by dataset_id ({'warmed': True} with warm)
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        if warm:
            params['warm'] = 'true'
        data = {'sort_by': sort_by}
        data.update(kwargs)
        return self._post("/api/sort_reads", data=data, params=params)

    def sort_by_analysis_rule(self, rule: dict, chrom: str = None, start: int = None,
                              end: int = None, spanning: Optional[bool] = None,
                              dataset_ids: Union[str, Sequence[str]] = None,
                              linked: bool = True, scope_windows: Sequence[Sequence[int]] = None,
                              peak_regions: Sequence[Sequence[int]] = None,
                              selected_genes: Optional[Sequence[dict]] = None,
                              peaks: Optional[Sequence[dict]] = None,
                              selected_peaks: Optional[Sequence[int]] = None,
                              peak_modes: Optional[dict] = None,
                              sample_seed: str = None) -> dict:
        """Run the same backend sort used by a UI Analysis Rules > Sort entry."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region["chrom"], region["start"], region["end"]
        term = self._analysis_rule_first_term(rule)
        transcription_state = self._analysis_rule_transcription_state(term)
        gene_ids = self._analysis_rule_gene_ids(rule, selected_genes) if transcription_state else None
        if transcription_state and not gene_ids:
            raise ValueError("Pol II state analysis-sort rules require selected genes or scope.geneId")
        windows = [list(map(int, window)) for window in scope_windows] if scope_windows is not None else self.resolve_analysis_rule_windows(
            rule, chrom=chrom, start=start, end=end, peaks=peaks, selected_peaks=selected_peaks,
            selected_genes=selected_genes, peak_modes=peak_modes,
        )
        if not windows:
            raise ValueError("Analysis sort rule has no regions in scope")
        metric = rule.get("metric", "count")
        backend_sort_by = "transcription_state" if transcription_state else self._analysis_sort_backend_mode(metric)
        body_kwargs = {
            "dataset_ids": self._list_param(dataset_ids) or [],
            "descending": rule.get("descending", True) is not False,
            "linked": linked,
            "selected_peak_windows": windows,
            "peak_regions": [list(map(int, region)) for region in peak_regions] if peak_regions is not None else self._analysis_rule_peak_windows(chrom, start, end, peaks),
            "sample_seed": sample_seed,
        }
        if transcription_state:
            body_kwargs["transcription_state"] = transcription_state
            body_kwargs["gene_ids"] = gene_ids
        else:
            # As the browser does: count rules send the size rule and the term's layer.
            if metric == "count":
                body_kwargs["rule"] = self._analysis_rule_payload_from_term(term)
            layer = self._analysis_rule_layer(term)
            if layer:
                body_kwargs["layer"] = layer
        return self.sort_reads(backend_sort_by, chrom=chrom, start=start, end=end, spanning=spanning, **body_kwargs)

    def sort_by_transcription_state(self, gene_ids: Union[str, Sequence[str]], state_kind: str = "elongating",
                                    chrom: str = None, start: int = None, end: int = None,
                                    spanning: Optional[bool] = None, dataset_ids: Union[str, Sequence[str]] = None,
                                    descending: bool = True, linked: bool = True,
                                    selected_peak_windows: Sequence[Sequence[int]] = None,
                                    sample_seed: str = None) -> dict:
        """Sort reads by a Pol II state metric using Transcription-panel definitions."""
        return self.sort_reads(
            "transcription_state",
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            dataset_ids=self._list_param(dataset_ids) or [],
            transcription_state=state_kind,
            gene_ids=self._list_param(gene_ids) or [],
            descending=descending,
            linked=linked,
            selected_peak_windows=[list(map(int, w)) for w in selected_peak_windows] if selected_peak_windows else None,
            sample_seed=sample_seed,
        )

    def filter_by_analysis_rule(self, rule: dict = None, chrom: str = None, start: int = None,
                                end: int = None, spanning: Optional[bool] = None,
                                dataset_ids: Union[str, Sequence[str]] = None,
                                metric: str = None, operator: str = None, threshold: float = None,
                                scope_windows: Sequence[Sequence[int]] = None,
                                peak_regions: Sequence[Sequence[int]] = None,
                                selected_genes: Optional[Sequence[dict]] = None,
                                peaks: Optional[Sequence[dict]] = None,
                                selected_peaks: Optional[Sequence[int]] = None,
                                peak_modes: Optional[dict] = None,
                                sample_seed: str = None,
                                transcription_state: str = None,
                                gene_ids: Union[str, Sequence[str]] = None,
                                layer: str = None,
                                rule_payload: dict = None,
                                pin: bool = False) -> dict:
        """Filter reads with the Analysis Rules backend endpoint.

        When ``pin=True`` the resulting read-id set is also pinned as the
        browser's active read filter (one /api/jupyter/filter POST per dataset),
        matching what the Filter tab does in the UI.
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region["chrom"], region["start"], region["end"]
        term = self._analysis_rule_first_term(rule or {})
        tx_state = transcription_state or self._analysis_rule_transcription_state(term)
        resolved_gene_ids = self._list_param(gene_ids) or (self._analysis_rule_gene_ids(rule, selected_genes) if tx_state and rule else [])
        if tx_state and not resolved_gene_ids:
            raise ValueError("Pol II state analysis-filter rules require selected genes, gene_ids, or scope.geneId")
        windows = [list(map(int, window)) for window in scope_windows] if scope_windows is not None else (
            self.resolve_analysis_rule_windows(
                rule, chrom=chrom, start=start, end=end, peaks=peaks, selected_peaks=selected_peaks,
                selected_genes=selected_genes, peak_modes=peak_modes,
            ) if rule else None
        )
        if rule and not windows:
            raise ValueError("Analysis filter rule has no regions in scope")
        body = {
            "dataset_ids": self._list_param(dataset_ids) or [],
            "metric": metric or (rule or {}).get("metric", "count"),
            "operator": operator or (rule or {}).get("operator", "gte"),
            "threshold": float(threshold if threshold is not None else (rule or {}).get("threshold", 1)),
            "sample_seed": sample_seed,
        }
        if windows:
            body["scope_windows"] = windows
        if peak_regions is not None:
            body["peak_regions"] = [list(map(int, region)) for region in peak_regions]
        elif rule:
            body["peak_regions"] = self._analysis_rule_peak_windows(chrom, start, end, peaks)
        if tx_state:
            body["transcription_state"] = tx_state
            body["gene_ids"] = resolved_gene_ids
        else:
            payload = rule_payload
            if payload is None and rule and body["metric"] == "count":
                payload = self._analysis_rule_payload_from_term(term)
            if payload is not None:
                body["rule"] = payload
            resolved_layer = layer or (self._analysis_rule_layer(term) if rule else None)
            if resolved_layer:
                body["layer"] = resolved_layer
        params = {"chrom": chrom, "start": int(start), "end": int(end), "spanning": self._spanning_param(spanning)}
        result = self._post("/api/filter_by_analysis_rule", data=body, params=params)
        if pin:
            self.pin_analysis_filter_result(result)
        return result

    def pin_analysis_filter_result(self, result: dict) -> dict:
        """Pin a ``filter_by_analysis_rule`` response as the browser's active
        per-dataset read filter (one /api/jupyter/filter POST per dataset).

        Returns a mapping of dataset_id -> the pin call's response.
        """
        if not result or not isinstance(result, dict):
            return {}
        per_dataset = (result.get("results") or {})
        pinned: dict = {}
        for dataset_id, payload in per_dataset.items():
            read_ids = (payload or {}).get("read_ids") or []
            pinned[dataset_id] = self.filter_reads(list(read_ids), dataset_id=dataset_id)
        return pinned

    def filter_reads_by_ids(self, read_ids: Sequence[str], dataset_id: str = None) -> dict:
        """Pin a specific set of read IDs as the browser's display filter.

        Identical wire shape to :py:meth:`filter_reads`; this name is the one
        the Copilot record set and the README catalog table point at because
        it reads more naturally in notebook code ("filter reads by ids = …").
        """
        return self.filter_reads(list(read_ids), dataset_id=dataset_id)

    def cluster_by_feature_rule(self, rule: dict, chrom: str = None, start: int = None,
                                end: int = None, spanning: Optional[bool] = None,
                                dataset_ids: Union[str, Sequence[str]] = None,
                                rules: Sequence[dict] = None, method: str = "kmeans",
                                k: int = 5, peaks: Optional[Sequence[dict]] = None,
                                selected_peaks: Optional[Sequence[int]] = None,
                                selected_genes: Optional[Sequence[dict]] = None,
                                peak_modes: Optional[dict] = None, **kwargs) -> dict:
        """Cluster reads using a UI Analysis Rules > Cluster feature rule."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region["chrom"], region["start"], region["end"]
        peak_regions = self.resolve_cluster_feature_rule_regions(
            rule, chrom=chrom, start=start, end=end, peaks=peaks,
            selected_peaks=selected_peaks, selected_genes=selected_genes, peak_modes=peak_modes,
        )
        if not peak_regions:
            raise ValueError("Cluster feature rule has no regions in scope")
        cluster_feature_rules = list(rules or [rule])
        return self.cluster_all(
            peak_regions=peak_regions,
            k=k,
            method=method,
            dataset_ids=self._list_param(dataset_ids) or None,
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            cluster_feature_rules=cluster_feature_rules,
            **kwargs,
        )

    def filter_by_transcription_state(self, gene_ids: Union[str, Sequence[str]], filters: dict = None,
                                      chrom: str = None, start: int = None,
                                      end: int = None, spanning: Optional[bool] = None,
                                      dataset_ids: Union[str, Sequence[str]] = None,
                                      pause: Optional[bool] = None,
                                      pic: Optional[bool] = None,
                                      elongating: Optional[int] = None,
                                      elongating_max: Optional[int] = None,
                                      sample_seed: str = None) -> dict:
        """
        Filter reads by transcription state criteria relative to gene(s).

        Args:
            gene_ids: Transcript ID or list of transcript IDs from GTF
            filters: dict with boolean/int flags:
                     {'pause': bool, 'pic': bool, 'elongating': int|None,
                      'elongating_max': int|None}
                     Keyword flags below are merged into this dict.
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only use spanning reads
            dataset_ids: Dataset IDs to filter (default: all)
            pause: Match reads with pause-proximal footprints
            pic: Match reads with PIC-state footprints
            elongating: Minimum Pol II-sized footprint count
            elongating_max: Optional maximum Pol II-sized footprint count

        Returns:
            dict with per-dataset 'filtered_ids', 'read_states', and 'summary'
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        merged_filters = dict(filters or {})
        for key, value in (
            ('pause', pause),
            ('pic', pic),
            ('elongating', elongating),
            ('elongating_max', elongating_max),
        ):
            if value is not None:
                merged_filters[key] = value
        data = {'gene_ids': self._list_param(gene_ids), 'filters': merged_filters}
        ds_list = self._list_param(dataset_ids)
        if ds_list:
            data['dataset_ids'] = ds_list
        if sample_seed:
            data['sample_seed'] = str(sample_seed)
        return self._post("/api/filter_by_transcription_state", data=data, params=params)

    def get_transcription_state_counts(self, gene_ids: Union[str, Sequence[str]],
                                       chrom: str = None, start: int = None,
                                       end: int = None, spanning: Optional[bool] = None,
                                       dataset_ids: Union[str, Sequence[str]] = None,
                                       sample_seed: str = None) -> dict:
        """Fetch the same state-count summary used when the browser panel opens."""
        return self.filter_by_transcription_state(
            gene_ids=gene_ids,
            filters={'pause': True, 'pic': True, 'elongating': 1},
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            dataset_ids=dataset_ids,
            sample_seed=sample_seed,
        )

    def get_pol2_com(self, gene_ids: List[str], dataset_ids: List[str] = None,
                     fp_size_min: int = 35, fp_size_max: int = 65,
                     n_bins: int = 100, chrom: str = None,
                     start: int = None, end: int = None,
                     spanning: Optional[bool] = None,
                     smoothing_sigma: float = None,
                     sample_seed: str = None) -> dict:
        """
        Pol II center-of-mass heatmap data sorted by COM position.

        Args:
            gene_ids: List of transcript IDs from GTF
            dataset_ids: Dataset IDs (default: all)
            fp_size_min: Min footprint size for Pol II (default: 35)
            fp_size_max: Max footprint size for Pol II (default: 65)
            n_bins: Number of bins across gene body (default: 100)
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only use spanning reads

        Returns:
            dict with per-dataset 'binary_matrix', 'smoothed_matrix',
            'com_values', 'read_ids', 'n_reads', 'n_bins', 'gene_body_size'
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        data: Dict[str, Any] = {
            'gene_ids': gene_ids,
            'fp_size_min': fp_size_min,
            'fp_size_max': fp_size_max,
            'n_bins': n_bins,
        }
        if smoothing_sigma is not None:
            data['smoothing_sigma'] = smoothing_sigma
        if sample_seed:
            data['sample_seed'] = str(sample_seed)
        if dataset_ids:
            data['dataset_ids'] = dataset_ids
        return self._post("/api/pol2_com", data=data, params=params)

    def fetch_pol2_com(self, chrom: str, start: int, end: int, spanning: bool,
                       dataset_ids: List[str], gene_ids: List[str],
                       fp_size_min: int = None, fp_size_max: int = None,
                       n_bins: int = None,
                       smoothing_sigma: float = None,
                       sample_seed: str = None) -> dict:
        """Alias matching the frontend `fetchPol2COM` helper."""
        return self.get_pol2_com(
            gene_ids=gene_ids,
            dataset_ids=dataset_ids,
            fp_size_min=35 if fp_size_min is None else fp_size_min,
            fp_size_max=65 if fp_size_max is None else fp_size_max,
            n_bins=100 if n_bins is None else n_bins,
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            smoothing_sigma=smoothing_sigma,
            sample_seed=sample_seed,
        )

    def autozoom(self, distance: int = 1000, chrom: str = None,
                 start: int = None, end: int = None,
                 spanning: Optional[bool] = None, **kwargs) -> dict:
        """
        Find the optimal window that maximizes spanning reads.

        Detects primer sites and clips inward for targeted DAF-seq data.

        Args:
            distance: How far to search in each direction (default: 1000bp)
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only use spanning reads
            **kwargs: Additional AutozoomRequest fields (dataset_ids,
                      min_reads, primer_clip, cluster_window)

        Returns:
            dict with optimal window coordinates
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        data = {'distance': distance}
        data.update(kwargs)
        return self._post("/api/autozoom", data=data, params=params)

    def dissolve_cluster(self, cluster_id: int, assignments: Dict[str, Dict[str, int]],
                         peak_regions: List[dict], dataset_ids: List[str] = None,
                         chrom: str = None, start: int = None, end: int = None,
                         spanning: Optional[bool] = None, sample_seed: str = None,
                         cluster_feature_rules: Sequence[dict] = None,
                         **kwargs) -> dict:
        """
        Dissolve a cluster by reassigning its reads to the nearest remaining clusters.

        Args:
            cluster_id: Cluster ID to dissolve
            assignments: Current assignments dict: {dataset_id: {read_id: cluster_id}}
            peak_regions: List of peak dicts with 'start', 'end', 'mode' keys
            dataset_ids: Dataset IDs (default: all)
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only use spanning reads
            **kwargs: Additional DissolveClusterRequest fields
                      (subnucleosomal_threshold, accessibility_threshold)

        Returns:
            dict with 'results' keyed by dataset_id, each containing
            updated 'assignments'

        Example:
            result = client.dissolve_cluster(
                cluster_id=3,
                assignments={ds: r['assignments'] for ds, r in clusters['results'].items()},
                peak_regions=[{'start': 1000, 'end': 1200, 'mode': 'accessibility'}],
            )
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        data = {
            'cluster_to_dissolve': cluster_id,
            'current_assignments': assignments,
            'peak_regions': peak_regions,
        }
        if dataset_ids:
            data['dataset_ids'] = dataset_ids
        if sample_seed:
            data['sample_seed'] = str(sample_seed)
        rules = self._cluster_feature_rules_for_regions(peak_regions, cluster_feature_rules)
        if rules:
            data['cluster_feature_rules'] = rules
        data.update(kwargs)
        return self._post("/api/dissolve_cluster", data=data, params=params)

    def get_cluster_vplot(self, chrom: str = None, start: int = None,
                          end: int = None, spanning: Optional[bool] = None,
                          size_bin: int = 10, pos_bin: int = 10,
                          size_min: int = 10, size_max: int = 300,
                          log_norm: bool = True, smooth: float = 1.0,
                          layer: str = None,
                          normalize: str = "per_cluster",
                          sample_seed: str = None,
                          mode: str = "midpoint",
                          row_normalize: bool = False,
                          row_min_footprints: int = 20) -> dict:
        """
        Get V-plot data (footprint size vs. genomic position) per cluster.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only use spanning reads
            size_bin: Footprint size bin width in bp (default: 10)
            pos_bin: Position bin width in bp (default: 10)
            size_min: Minimum footprint size to include (default: 10)
            size_max: Maximum footprint size to include (default: 300)
            log_norm: Log-normalize counts (default: True)
            smooth: Gaussian smoothing sigma (default: 1.0, 0 = off)
            layer: Optional annotation layer to use for intervals (e.g. 'tf', 'fire', 'nuc')
            normalize: 'per_cluster' or 'shared' color scaling
            mode: 'midpoint' (traditional: each footprint counted at its centre)
                or 'span' (full footprint: each footprint adds to every position
                it covers, in its size row)
            row_normalize: divide each size row by its mean across the window
                (enrichment of that footprint size at each position over the
                window's expectation for that size)
            row_min_footprints: with row_normalize, size rows drawn from fewer
                footprints than this are left blank (default 20)

        Returns:
            dict with 'data' keyed by dataset_id, each containing per-cluster
            V-plot matrices with 'matrix', 'size_min', 'size_max', etc.

        Example:
            vplot = client.get_cluster_vplot(size_bin=5, size_max=500)
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'region_start': int(start), 'region_end': int(end)}
        data = {
            'size_bin': size_bin, 'pos_bin': pos_bin,
            'size_min': size_min, 'size_max': size_max,
            'log_norm': log_norm, 'smooth': smooth,
            'layer': self._normalize_annotation_layer(layer),
            'normalize': normalize,
            'mode': mode,
            'row_normalize': bool(row_normalize),
            'row_min_footprints': int(row_min_footprints),
        }
        if sample_seed:
            data['sample_seed'] = str(sample_seed)
        return self._post("/api/cluster/vplot", data=data, params=params)

    def get_footprint_size_enrichment(self, chrom: str = None, start: int = None, end: int = None,
                                      group_by: str = "all", normalization: str = "row",
                                      mode: str = "span", size_bin: int = 10, pos_bin: int = 10,
                                      size_min: int = 10, size_max: int = 300,
                                      sigma_size_bp: float = 10.0, sigma_pos_bp: float = 20.0,
                                      min_footprints: int = 20, layer: str = "all_footprints",
                                      dataset_ids: list = None, sample_seed: str = None) -> dict:
        """Footprint size enrichment: footprint size (rows) by position (columns), no clustering needed.

        The values themselves are returned (not scaled; blank cells None), with
        ``n_reads`` and ``n_footprints`` per matrix.

        Args:
            group_by: 'all' (one matrix per dataset, under cluster key -1) or
                'cluster' (one per cluster of the current clustering)
            normalization: 'row' (each size row over its mean across the window:
                enrichment, 1 = average), 'column' (each position over its mean
                across sizes), 'oe' (observed / expected from both margins) or
                'raw' (counts)
            mode: 'span' (full footprint) or 'midpoint' (classic V-plot)
            sigma_size_bp, sigma_pos_bp: Gaussian sigma in bp down the size axis
                and along positions (0 = off on that axis)
            min_footprints: rows (row, oe) or columns (column) drawn from fewer
                footprints are left blank
            layer: 'all_footprints' (default: the Nuc and TF layers together,
                each footprint once), a layer ('nuc', 'tf', 'fire', a
                footprint-class layer) or None (the calls only)

        Example:
            se = client.get_footprint_size_enrichment()
            m = se['data'][dataset_id]['-1']['matrix']
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'region_start': int(start), 'region_end': int(end)}
        data = {
            'size_bin': size_bin, 'pos_bin': pos_bin, 'size_min': size_min, 'size_max': size_max,
            'mode': mode, 'group_by': group_by, 'normalization': normalization,
            'sigma_size_bp': float(sigma_size_bp), 'sigma_pos_bp': float(sigma_pos_bp),
            'row_min_footprints': int(min_footprints), 'raw_values': True,
            'layer': self._normalize_annotation_layer(layer),
        }
        if dataset_ids:
            data['dataset_ids'] = list(dataset_ids)
        if sample_seed:
            data['sample_seed'] = str(sample_seed)
        return self._post("/api/cluster/vplot", data=data, params=params)

    def fetch_cluster_vplot(self, chrom: str, region_start: int, region_end: int,
                            size_bin: int = 5, pos_bin: int = 5,
                            size_min: int = 10, size_max: int = 300,
                            log_norm: bool = True, smooth: float = 1.0,
                            layer: str = None,
                            normalize: str = "per_cluster",
                            sample_seed: str = None,
                            mode: str = "midpoint",
                            row_normalize: bool = False,
                            row_min_footprints: int = 20) -> dict:
        """Alias matching the frontend `fetchClusterVPlot` helper."""
        return self.get_cluster_vplot(
            chrom=chrom,
            start=region_start,
            end=region_end,
            size_bin=size_bin,
            pos_bin=pos_bin,
            size_min=size_min,
            size_max=size_max,
            log_norm=log_norm,
            smooth=smooth,
            layer=layer,
            normalize=normalize,
            sample_seed=sample_seed,
            mode=mode,
            row_normalize=row_normalize,
            row_min_footprints=row_min_footprints,
        )

    def fetch_cluster_v_plot(self, *args, **kwargs) -> dict:
        """Acronym-preserving alias for `fetch_cluster_vplot`."""
        return self.fetch_cluster_vplot(*args, **kwargs)

    def get_cluster_projection(self, peak_regions: List[dict],
                               dataset_ids: List[str] = None,
                               chrom: str = None, start: int = None, end: int = None,
                               spanning: Optional[bool] = None,
                               method: str = "tsne",
                               n_components: int = 2,
                               simulate_autocull: bool = False,
                               min_fraction: float = 0.05,
                               max_cosine_similarity: float = 0.95,
                               subnucleosomal_threshold: int = 90,
                               accessibility_threshold: float = 0.5,
                               sample_seed: str = None,
                               cluster_feature_rules: Sequence[dict] = None,
                               max_reads: int = None,
                               include_strands: bool = False,
                               map_read_ids: Dict[str, List[str]] = None) -> dict:
        """Project clustered reads into t-SNE (default), PCA or UMAP coordinates.

        Mirrors the Cluster Detail projection tab and can optionally simulate
        autoculling before committing an autocull operation. The same reads,
        settings and sample_seed give the same t-SNE map; `projection_params`
        in the response records its seed, perplexity and feature digest.
        `max_reads` caps how many reads t-SNE embeds (the rest are placed by
        their nearest embedded reads). `map_read_ids` (dataset id -> read
        ids) lays the t-SNE map out from those reads only (after cluster
        refill: the fit's members, as the browser's projection sort does) and
        places every other read on it. Use `get_projection_table` for a
        per-read DataFrame.
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        data = {
            'dataset_ids': dataset_ids or [],
            'peak_regions': peak_regions,
            'method': method,
            'n_components': int(n_components),
            'simulate_autocull': simulate_autocull,
            'min_fraction': min_fraction,
            'max_cosine_similarity': max_cosine_similarity,
            'subnucleosomal_threshold': subnucleosomal_threshold,
            'accessibility_threshold': accessibility_threshold,
        }
        if sample_seed:
            data['sample_seed'] = str(sample_seed)
        if max_reads:
            data['max_reads'] = int(max_reads)
        if include_strands:
            data['include_strands'] = True
        if map_read_ids:
            data['map_read_ids'] = {str(k): [str(r) for r in v] for k, v in map_read_ids.items()}
        rules = self._cluster_feature_rules_for_regions(peak_regions, cluster_feature_rules)
        if rules:
            data['cluster_feature_rules'] = rules
        return self._post("/api/cluster_projection", data=data, params=params)

    def get_projection_table(self, method: str = "tsne",
                             dataset_ids: List[str] = None,
                             chrom: str = None, start: int = None, end: int = None,
                             peak_regions: List[dict] = None,
                             spanning: Optional[bool] = None,
                             sample_seed: str = None,
                             max_reads: int = None,
                             cluster_feature_rules: Sequence[dict] = None,
                             path: str = None):
        """Per-read map of the clustered reads as a DataFrame (t-SNE by default).

        One row per read: read_name, dataset, strand (DAF CT/GA),
        alignment_strand, cluster, tsne_x, tsne_y, embedded. The map's
        parameters (seed, perplexity, neighbours, feature digest, region) are
        in ``df.attrs["projection"]``. Without peak_regions the peaks each
        dataset was clustered on are used, as in the Projection tab. With
        `path`, also writes a TSV whose '#' header lines hold the parameters
        (the same file as the Projection tab's Export).

        t-SNE keeps each read's nearest neighbours together; distances between
        groups and group sizes on the map are not meaningful.
        """
        response = self.get_cluster_projection(
            peak_regions=peak_regions or [],
            dataset_ids=dataset_ids,
            chrom=chrom, start=start, end=end,
            spanning=spanning,
            method=method,
            sample_seed=sample_seed,
            cluster_feature_rules=cluster_feature_rules,
            max_reads=max_reads,
            include_strands=True,
        )
        if response.get("error"):
            raise RuntimeError(response["error"])
        df = projection_table_from_response(response)
        if path:
            write_projection_table(df, path)
        return df

    def cluster_matched_views(self, views: Sequence[dict], mode: str = "joint", k: int = 5,
                              method: str = "kmeans", match_labels: bool = True,
                              balance_views: bool = True, bins_per_feature: int = 20,
                              max_reads: int = None, sample_seed: str = None,
                              subnucleosomal_threshold: int = 90,
                              accessibility_threshold: float = 0.5) -> dict:
        """Cluster two comparison views (haplotypes, loci) on their matched features (the Haplotype panel's Cluster).

        Args:
            views: Two views, each ``{"id", "chrom", "start", "end", "panels": [{"dataset_id", "result_key", ...}],
                "peak_regions": [{"start", "end", "mode"}], "reverse": False}``; feature i of each view is matched.
            mode: ``"joint"`` (one model over both views: shared states) or ``"separate"`` (one model per view).
            match_labels: Separate mode only. True (default): each later view's states take the number of the first
                view's nearest state (centroid on the matched features, one to one), so cluster numbers, colours and
                order mean the closest state in both views (``label_space`` ``per_view_matched``). False: each view's
                states numbered apart (``per_view``).

        Returns the server's response: per result key ``assignments`` and ``cluster_counts``, ``label_space``.
        """
        data = {"views": list(views), "mode": mode, "k": int(k), "method": method,
                "match_labels": bool(match_labels), "balance_views": bool(balance_views),
                "bins_per_feature": int(bins_per_feature),
                "subnucleosomal_threshold": int(subnucleosomal_threshold),
                "accessibility_threshold": float(accessibility_threshold)}
        if max_reads:
            data["max_reads"] = int(max_reads)
        if sample_seed:
            data["sample_seed"] = str(sample_seed)
        return self._post("/api/cluster_matched_views", data=data)

    def sort_by_projection(self, dataset_ids: List[str] = None,
                           chrom: str = None, start: int = None, end: int = None,
                           peak_regions: List[dict] = None,
                           spanning: Optional[bool] = None,
                           sample_seed: str = None,
                           subnucleosomal_threshold: int = 90,
                           max_reads: int = None,
                           cluster_feature_rules: Sequence[dict] = None,
                           map_read_ids: Dict[str, List[str]] = None) -> dict:
        """Read order along the t-SNE map (the toolbar's Sort > By projection).

        Clusters follow a path through their centroids on the map and each
        cluster's reads a nearest-neighbour path, so neighbours on the map are
        next to each other. Returns {"results": {dataset: {"cluster_order",
        "read_sort_order"}}, "projection_params": ...}. Needs a clustering.
        `map_read_ids` (dataset id -> read ids) lays the map out from those
        reads only and places the rest on it (the browser sends the fit's
        members when hidden clusters were filled from all reads).
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        data = {'dataset_ids': dataset_ids or [], 'sort_by': 'projection'}
        # The same map get_projection_table draws for these settings.
        projection = {'subnucleosomal_threshold': int(subnucleosomal_threshold)}
        if peak_regions:
            projection['peak_regions'] = peak_regions
            rules = self._cluster_feature_rules_for_regions(peak_regions, cluster_feature_rules)
            if rules:
                projection['cluster_feature_rules'] = rules
        if max_reads:
            projection['max_reads'] = int(max_reads)
        if map_read_ids:
            projection['map_read_ids'] = {str(k): [str(r) for r in v] for k, v in map_read_ids.items()}
        data['projection'] = projection
        if sample_seed:
            data['sample_seed'] = str(sample_seed)
        return self._post("/api/sort_reads", data=data, params=params)

    def fetch_cluster_projection(self, chrom: str, start: int, end: int,
                                 dataset_ids: List[str],
                                 peak_regions: List[dict],
                                 method: str = "tsne",
                                 spanning: Optional[bool] = None,
                                 simulate_autocull: bool = False,
                                 min_fraction: float = 0.05,
                                 max_cosine_similarity: float = 0.95,
                                 subnucleosomal_threshold: int = 90,
                                 accessibility_threshold: float = 0.5,
                                 n_components: int = 2,
                                 sample_seed: str = None,
                                 cluster_feature_rules: Sequence[dict] = None) -> dict:
        """Alias matching the frontend `fetchClusterProjection` helper."""
        return self.get_cluster_projection(
            peak_regions=peak_regions,
            dataset_ids=dataset_ids,
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            method=method,
            n_components=n_components,
            simulate_autocull=simulate_autocull,
            min_fraction=min_fraction,
            max_cosine_similarity=max_cosine_similarity,
            subnucleosomal_threshold=subnucleosomal_threshold,
            accessibility_threshold=accessibility_threshold,
            sample_seed=sample_seed,
            cluster_feature_rules=cluster_feature_rules,
        )

    def get_read_stats(self, read_ids_by_dataset: Union[Dict[str, List[str]], List[str]],
                       chrom: str = None, start: int = None, end: int = None,
                       spanning: Optional[bool] = None, as_dataframe: bool = True,
                       dataset_id: str = None,
                       sample_seed: str = None,
                       include_duplicates: Optional[bool] = None,
                       include_qcfail: Optional[bool] = None,
                       hide_uncalled: Optional[bool] = None,
                       min_fp_quality: Optional[int] = None,
                       min_footprints: Optional[int] = None) -> Union[dict, 'pd.DataFrame']:
        """
        Get per-read alignment and footprint statistics.

        Args:
            read_ids_by_dataset: Dict mapping dataset_id to read IDs, or a
                plain list of read IDs for ``dataset_id``
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            spanning: Only use spanning reads
            as_dataframe: Return per_read as DataFrame (default: True)
            dataset_id: Dataset used when read_ids_by_dataset is a list
                (default: first loaded dataset)
            sample_seed: Optional seed for reproducible backend working-set caps
            include_duplicates, include_qcfail, hide_uncalled, min_fp_quality:
                The read track's filters, as Read Stats applies them (default:
                the client's read policy, else the browser's defaults). The
                server's active quality filters (:meth:`set_quality_filters`)
                apply too.
            min_footprints: Min footprints as the read track applies it (-1:
                all reads, including uncalled); the reads it hides in the region
                are counted by reason in the summary.

        Returns:
            If as_dataframe: DataFrame with per-read stats
            If not: raw dict with 'per_read', 'aggregate', and histogram fields

        Example:
            # Get stats for reads in the current view
            reads = client.get_reads()
            stats = client.get_read_stats(reads['id'].tolist()[:10])
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        read_ids_by_dataset = self._normalize_read_ids_by_dataset(read_ids_by_dataset, dataset_id)
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        data = {'read_ids_by_dataset': read_ids_by_dataset}
        if sample_seed:
            data['sample_seed'] = str(sample_seed)
        # The body is authoritative for Read Stats: the whole resolved policy goes in it (Codex r2 H1).
        data.update(self._read_policy_values(include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                                             hide_uncalled=hide_uncalled, min_fp_quality=min_fp_quality,
                                             min_footprints=min_footprints))
        resp = self._post("/api/reads/stats", data=data, params=params)
        resp = self._read_stats_with_viewer_order(resp, read_ids_by_dataset)
        if as_dataframe:
            pd = _ensure_pandas()
            per_read = resp.get('per_read', [])
            if not per_read:
                return pd.DataFrame()
            return pd.DataFrame(per_read)
        return resp

    def get_read_stats_tsv(self, read_ids_by_dataset: Union[Dict[str, List[str]], List[str]],
                           chrom: str = None, start: int = None, end: int = None,
                           spanning: Optional[bool] = None, dataset_id: str = None,
                           sample_seed: str = None,
                           columns: Sequence[str] = None) -> str:
        """Return selected read stats as TSV in browser/table viewer order."""
        normalized_ids = self._normalize_read_ids_by_dataset(read_ids_by_dataset, dataset_id)
        resp = self.get_read_stats(
            read_ids_by_dataset=normalized_ids,
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            dataset_id=dataset_id,
            sample_seed=sample_seed,
            as_dataframe=False,
        )
        selected_columns = list(columns or READ_STATS_TSV_COLUMNS)
        lines = ["\t".join(selected_columns)]
        for row in resp.get("per_read", []) or []:
            lines.append("\t".join(self._tsv_cell(row.get(col)) for col in selected_columns))
        return "\n".join(lines) + "\n"

    def save_read_stats_tsv(self, filepath: str,
                            read_ids_by_dataset: Union[Dict[str, List[str]], List[str]],
                            chrom: str = None, start: int = None, end: int = None,
                            spanning: Optional[bool] = None, dataset_id: str = None,
                            sample_seed: str = None,
                            columns: Sequence[str] = None) -> str:
        """Write ``get_read_stats_tsv()`` output to ``filepath`` and return the path."""
        text = self.get_read_stats_tsv(
            read_ids_by_dataset=read_ids_by_dataset,
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            dataset_id=dataset_id,
            sample_seed=sample_seed,
            columns=columns,
        )
        with open(filepath, "w", encoding="utf-8") as handle:
            handle.write(text)
        return filepath

    def fetch_read_stats(self, chrom: str, start: int, end: int,
                         spanning: bool,
                         read_ids_by_dataset: Dict[str, List[str]],
                         sample_seed: str = None) -> dict:
        """Alias matching the frontend `fetchReadStats` helper."""
        return self.get_read_stats(
            read_ids_by_dataset=read_ids_by_dataset,
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            as_dataframe=False,
            sample_seed=sample_seed,
        )

    def design_primers(self, chrom: str = None, start: int = None, end: int = None,
                       min_product: int = 5000, max_product: int = 50000,
                       min_tm: float = 55.0, max_tm: float = 65.0,
                       max_results: int = 5,
                       tm_method: str = "primer3",
                       check_tandem_repeats: bool = True,
                       **kwargs) -> dict:
        """
        Design PCR primers for a genomic region.

        Requires FASTA and BLAST database to be configured.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Target region start
            end: Target region end
            min_product: Minimum product size in bp (default: 5000)
            max_product: Maximum product size in bp (default: 20000)
            min_tm: Minimum melting temperature (default: 55)
            max_tm: Maximum melting temperature (default: 65)
            max_results: Number of primer pairs to return (default: 5)
            **kwargs: Additional PrimerDesignRequest fields
                      (max_tm_diff, min_len, max_len, max_g_count, optimize_for, min_spacing)

        Returns:
            dict with 'success', 'pairs' (list of primer pair dicts),
            and backward-compatible 'pair' (top result)

        Example:
            primers = client.design_primers(chrom='chr1', start=10000, end=11000)
            for pair in primers['pairs']:
                print(pair['fwd_seq'], pair['rev_seq'])
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        data = {
            'chrom': chrom, 'start': int(start), 'end': int(end),
            'min_product': min_product, 'max_product': max_product,
            'min_tm': min_tm, 'max_tm': max_tm,
            'max_results': max_results,
            'tm_method': tm_method,
            'check_tandem_repeats': check_tandem_repeats,
        }
        data.update(kwargs)
        return self._post("/api/design_primers", data=data)

    def get_annotations(self, chrom: str = None, start: int = None, end: int = None,
                        dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                        file_ids: Optional[Union[str, Sequence[str]]] = None,
                        as_dataframe: bool = True,
                        sample_seed: str = None) -> Union[dict, 'pd.DataFrame']:
        """
        Get per-read annotations (e.g., FiberCNN/factorCNN predictions) in a region.

        Args:
            chrom: Chromosome (auto-detected if omitted)
            start: Start position
            end: End position
            dataset_ids: Dataset IDs to query (default: all)
            file_ids: Annotation file IDs to query (default: all active)
            as_dataframe: Return as DataFrame (default: True)
            sample_seed: Optional seed for reproducible backend working-set caps

        Returns:
            If as_dataframe: DataFrame with columns dataset_id, read_name,
                            type, start, end, confidence
            If not: raw dict with 'annotations' and 'types'

        Example:
            anns = client.get_annotations()
            zld_reads = anns[anns['type'] == 'zld']['read_name'].unique()
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end)}
        dataset_ids_param = self._comma_param(dataset_ids)
        if dataset_ids_param:
            params['dataset_ids'] = dataset_ids_param
        file_ids_param = self._comma_param(file_ids)
        if file_ids_param:
            params['file_ids'] = file_ids_param
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        resp = self._get("/api/annotations/region", params=params)
        if as_dataframe:
            pd = _ensure_pandas()
            # Flatten {dataset_id: {read_name: [{type, start, end, ...}]}} → rows,
            # keeping which dataset each molecule is from (read names can repeat
            # across datasets with different annotations). Older servers send
            # only the flat per-read union.
            rows = []
            by_dataset = resp.get('annotations_by_dataset')
            if isinstance(by_dataset, dict):
                for dataset_id, per_read in by_dataset.items():
                    for read_name, ann_list in (per_read or {}).items():
                        for ann in ann_list:
                            rows.append({'dataset_id': dataset_id, 'read_name': read_name, **ann})
            else:
                for read_name, ann_list in resp.get('annotations', {}).items():
                    for ann in ann_list:
                        rows.append({'read_name': read_name, **ann})
            if not rows:
                columns = ['read_name', 'type', 'start', 'end', 'confidence']
                return pd.DataFrame(columns=(['dataset_id'] + columns) if isinstance(by_dataset, dict) else columns)
            return pd.DataFrame(rows)
        return resp

    def get_annotations_for_region(self, chrom: str = None, start: int = None, end: int = None,
                                   dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                                   file_ids: Optional[Union[str, Sequence[str]]] = None,
                                   as_dataframe: bool = True,
                                   sample_seed: str = None) -> Union[dict, 'pd.DataFrame']:
        """Alias matching the frontend API name for per-read annotations."""
        return self.get_annotations(
            chrom=chrom,
            start=start,
            end=end,
            dataset_ids=dataset_ids,
            file_ids=file_ids,
            as_dataframe=as_dataframe,
            sample_seed=sample_seed,
        )

    # =========================================================================
    # Peak and Sequence Methods
    # =========================================================================

    def set_fasta(self, fasta_path: str, *, safety_checkpoint: bool = True) -> bool:
        """
        Set reference genome FASTA file for sequence extraction.

        Args:
            fasta_path: Path to reference genome FASTA file
            safety_checkpoint: When True (default), saves an automatic safety
                checkpoint before replacing the reference (R11-H12).

        Returns:
            True if successful

        Example:
            client.set_fasta("/path/to/genome.fa")
        """
        receipt = None
        if safety_checkpoint:
            receipt = self._maybe_safety_checkpoint(
                "Before changing reference FASTA",
                reason="before_reference_change",
                wait_for_browser=True,
                timeout=30.0,
                skip_if_empty=True,
            )
        hdrs = self._safety_mutation_headers(receipt)
        try:
            result = self._post_response(
                "/api/load_fasta",
                params={'path': fasta_path},
                timeout=300,
                headers=hdrs or None,
            ).json()
        finally:
            self._release_protection_best_effort(receipt)
        if not result.get('success'):
            raise ValueError(result.get('error') or result.get('message') or 'Failed to load FASTA')
        return True

    def get_peaks(self, selected_only: bool = False, as_dataframe: bool = True) -> Union[pd.DataFrame, List[dict]]:
        """
        Get peak coordinates from browser.

        Returns peaks synced from the browser, including both auto-detected
        and user-drawn custom peaks.

        Args:
            selected_only: Only return peaks that are selected in the browser
            as_dataframe: Return as pandas DataFrame (default: True)

        Returns:
            DataFrame or list with columns:
                - index: Peak index
                - chrom: Chromosome
                - start: Start position (genomic coordinates)
                - end: End position (genomic coordinates)
                - layer: Layer (0=NDR/accessible, 1=nucleosome, etc.)
                - score: Peak score (if available)
                - isCustom: True if user-drawn peak
                - isSelected: True if selected in browser

        Example:
            peaks = client.get_peaks()
            selected = client.get_peaks(selected_only=True)
        """
        result = self._get("/api/jupyter/peaks", {'selected_only': str(selected_only).lower()})
        peaks = result.get('peaks', [])

        if as_dataframe:
            pd = _ensure_pandas()
            if not peaks:
                return pd.DataFrame(columns=['index', 'chrom', 'start', 'end', 'layer', 'score', 'isCustom', 'isSelected'])
            return pd.DataFrame(peaks)
        return peaks

    @staticmethod
    def _bed_field(value: Any) -> str:
        is_nan = False
        try:
            is_nan = bool(value != value)
        except Exception:
            is_nan = False
        if value is None or value == "" or is_nan:
            return "."
        return str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")

    @staticmethod
    def _bed_score(score: Any) -> int:
        try:
            value = float(score)
        except (TypeError, ValueError):
            return 0
        if value != value:
            return 0
        scaled = value * 1000 if value <= 1 else value
        return max(0, min(1000, int(round(scaled))))

    @staticmethod
    def _peak_name(peak: Dict[str, Any]) -> str:
        return (
            peak.get("sourceLabel")
            or peak.get("ruleName")
            or ("custom_peak" if peak.get("isCustom") else f"peak_{peak.get('index', '')}".rstrip("_"))
        )

    @staticmethod
    def _json_safe(value):
        """Convert pandas/numpy scalar values into JSON-safe Python values."""
        if hasattr(value, "item"):
            value = value.item()
        try:
            if value != value:
                return None
        except Exception:
            pass
        if isinstance(value, dict):
            cleaned = {}
            for k, v in value.items():
                cleaned_value = BrowserClient._json_safe(v)
                if cleaned_value is not None:
                    cleaned[k] = cleaned_value
            return cleaned
        if isinstance(value, (list, tuple)):
            return [BrowserClient._json_safe(v) for v in value]
        return value

    @classmethod
    def _peak_records(cls, peaks: Union[List[dict], "pd.DataFrame"]) -> List[dict]:
        if hasattr(peaks, "to_dict"):
            rows = peaks.to_dict("records")
        else:
            rows = list(peaks or [])
        return [cls._json_safe(dict(row)) for row in rows]

    @classmethod
    def format_peak_bed(cls, peaks: Union[List[dict], "pd.DataFrame"]) -> str:
        """
        Format peaks as FiberBrowser BED6+ text.

        Accepts either the list/dict output from ``get_peaks(as_dataframe=False)``
        or a DataFrame with equivalent columns.
        """
        peak_rows = cls._peak_records(peaks)

        lines = [
            "# fiberbrowser_peaks_v1",
            "# columns=" + "\t".join(PEAK_BED_COLUMNS),
        ]
        sorted_peaks = sorted(
            peak_rows,
            key=lambda p: (str(p.get("chrom") or ""), int(p.get("start") or 0), int(p.get("end") or 0)),
        )
        for peak in sorted_peaks:
            score = peak.get("score")
            row = [
                peak.get("chrom"),
                int(peak.get("start", 0)),
                int(peak.get("end", 0)),
                cls._peak_name(peak),
                cls._bed_score(score),
                ".",
                peak.get("ruleId") or peak.get("rule_id"),
                peak.get("ruleName") or peak.get("rule_name"),
                peak.get("source"),
                peak.get("layer", 0),
                score,
                peak.get("threshold"),
                1 if peak.get("isSelected") or peak.get("selected") else 0,
                peak.get("mode") or "accessibility",
                1 if peak.get("isCustom") or peak.get("is_custom") else 0,
                peak.get("color") or peak.get("sourceColor"),
            ]
            lines.append("\t".join(cls._bed_field(v) for v in row))
        return "\n".join(lines) + "\n"

    def get_peaks_bed(self, selected_only: bool = False) -> str:
        """Return current browser peaks as FiberBrowser BED6+ text."""
        return self.format_peak_bed(self.get_peaks(selected_only=selected_only, as_dataframe=False))

    def save_peaks_bed(self, filepath: str, selected_only: bool = False) -> str:
        """Write current browser peaks as FiberBrowser BED6+ and return the path."""
        with open(filepath, "w", encoding="utf-8") as handle:
            handle.write(self.get_peaks_bed(selected_only=selected_only))
        return filepath

    @staticmethod
    def parse_peak_bed(text: str) -> List[dict]:
        """Parse BED3/BED6 or FiberBrowser BED6+ peak text into peak dicts."""
        entries: List[dict] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith("track") or line.startswith("browser"):
                continue
            fields = line.split("\t") if "\t" in line else line.split()
            if len(fields) < 3:
                continue
            try:
                start = int(float(fields[1]))
                end = int(float(fields[2]))
            except (TypeError, ValueError):
                continue
            if end <= start:
                continue

            def optional(idx: int) -> Optional[str]:
                if idx >= len(fields) or fields[idx] in ("", "."):
                    return None
                return fields[idx]

            def optional_float(idx: int) -> Optional[float]:
                value = optional(idx)
                if value is None:
                    return None
                try:
                    return float(value)
                except ValueError:
                    return None

            def optional_bool(idx: int) -> Optional[bool]:
                value = (optional(idx) or "").lower()
                if value in ("1", "true", "yes", "selected"):
                    return True
                if value in ("0", "false", "no", "unselected"):
                    return False
                return None

            score = optional_float(10)
            if score is None:
                bed_score = optional_float(4)
                score = (bed_score / 1000) if bed_score and bed_score > 0 else None

            layer = optional_float(9)
            entry = {
                "chrom": fields[0],
                "start": max(0, start),
                "end": max(0, end),
            }
            if optional(3) is not None:
                entry["name"] = optional(3)
            if score is not None:
                entry["score"] = score
            if optional(6) is not None:
                entry["ruleId"] = optional(6)
            if optional(7) is not None:
                entry["ruleName"] = optional(7)
            if optional(8) is not None:
                entry["source"] = optional(8)
            if layer is not None:
                entry["layer"] = int(layer)
            if optional_float(11) is not None:
                entry["threshold"] = optional_float(11)
            selected = optional_bool(12)
            if selected is not None:
                entry["selected"] = selected
            if optional(13) is not None:
                entry["mode"] = optional(13)
            is_custom = optional_bool(14)
            if is_custom is not None:
                entry["isCustom"] = is_custom
            if optional(15) is not None:
                entry["color"] = optional(15)
            entries.append(entry)
        return entries

    @classmethod
    def load_peak_bed(cls, filepath: str, as_dataframe: bool = True) -> Union["pd.DataFrame", List[dict]]:
        """Load BED3/BED6 or FiberBrowser BED6+ peaks from disk."""
        with open(filepath, "r", encoding="utf-8") as handle:
            entries = cls.parse_peak_bed(handle.read())
        if as_dataframe:
            pd = _ensure_pandas()
            return pd.DataFrame(entries)
        return entries

    @classmethod
    def peak_bed_regions(cls, filepath: str, mode: str = "accessibility") -> List[dict]:
        """Load a BED file as ``cluster_all(peak_regions=...)`` region dicts."""
        return [
            {"start": p["start"], "end": p["end"], "mode": p.get("mode") or mode}
            for p in cls.load_peak_bed(filepath, as_dataframe=False)
        ]

    def set_peaks(self, peaks: Union[List[dict], "pd.DataFrame"], chrom: str = None,
                  label: str = None, lock: bool = True, select: bool = True,
                  replace_existing: bool = True) -> dict:
        """
        Push a peak set into the live browser and optionally lock it.

        This is the notebook-controlled counterpart to importing a BED file in
        the UI. Peaks may be BED-parsed dicts or a DataFrame with chrom/start/end
        columns. If ``chrom`` is provided, peaks without a chrom field are
        assigned to that chromosome.
        """
        rows = []
        for peak in self._peak_records(peaks):
            row = dict(peak)
            if chrom and not row.get("chrom"):
                row["chrom"] = chrom
            if "selected" not in row and "isSelected" in row:
                row["selected"] = bool(row["isSelected"])
            rows.append(row)
        return self._post("/api/jupyter/import_peaks", {
            "peaks": rows,
            "chrom": chrom,
            "label": label,
            "lock": bool(lock),
            "select": bool(select),
            "replace_existing": bool(replace_existing),
        })

    def import_peaks_bed(self, filepath: str, chrom: str = None, label: str = None,
                         lock: bool = True, select: bool = True,
                         replace_existing: bool = True, goto: bool = False,
                         padding: int = 500) -> dict:
        """
        Load a BED3/BED6/FiberBrowser BED6+ peak file into the live browser.

        Args:
            filepath: BED file produced by ``save_peaks_bed`` or any BED3+ file.
            chrom: Optional chromosome to import; defaults to the BED chroms.
            label: Optional label for imported peak rules.
            lock: Lock peaks after import so autoscan cannot shift them.
            select: Select imported peaks for downstream clustering/analysis.
            replace_existing: Remove previous imported peak rules and active
                peak calls before importing. Defaults to True for reproducible
                reloads from notebooks.
            goto: Navigate to the imported peak span before import.
            padding: Base pairs of padding for ``goto=True``.
        """
        peaks = self.load_peak_bed(filepath, as_dataframe=False)
        if goto and peaks:
            target_chrom = chrom or peaks[0].get("chrom")
            target_peaks = [p for p in peaks if not target_chrom or p.get("chrom") == target_chrom]
            if target_chrom and target_peaks:
                view_start = max(0, min(int(p["start"]) for p in target_peaks) - int(padding))
                view_end = max(int(p["end"]) for p in target_peaks) + int(padding)
                self.goto(target_chrom, view_start, view_end)
        return self.set_peaks(
            peaks,
            chrom=chrom,
            label=label,
            lock=lock,
            select=select,
            replace_existing=replace_existing,
        )

    def import_peak_bed(self, filepath: str, **kwargs) -> dict:
        """Alias for ``import_peaks_bed``."""
        return self.import_peaks_bed(filepath, **kwargs)

    def reload_peaks_bed(self, filepath: str, **kwargs) -> dict:
        """Alias for ``import_peaks_bed``."""
        return self.import_peaks_bed(filepath, **kwargs)

    def get_peak_sequences(self, peaks: pd.DataFrame = None, extend: int = 0,
                           strand: str = "+", as_dataframe: bool = True) -> Union[pd.DataFrame, List[dict]]:
        """
        Extract DNA sequences for peaks.

        Requires FASTA file to be configured via set_fasta().

        Args:
            peaks: DataFrame with chrom, start, end columns (default: all peaks from browser)
            extend: Extend each peak by this many bp on each side (default: 0)
            strand: "+" for forward, "-" for reverse complement
            as_dataframe: Return as pandas DataFrame (default: True)

        Returns:
            DataFrame or list with columns:
                - chrom: Chromosome
                - start: Start position (after extension)
                - end: End position (after extension)
                - name: Region name
                - sequence: DNA sequence
                - length: Sequence length

        Example:
            # Get all peaks with 100bp flanking
            seqs = client.get_peak_sequences(extend=100)

            # Get sequences for specific peaks
            my_peaks = peaks[peaks['layer'] == 0]
            seqs = client.get_peak_sequences(my_peaks, extend=50)

            # Write as FASTA
            with open("peaks.fa", "w") as f:
                for _, row in seqs.iterrows():
                    f.write(f">{row['chrom']}:{row['start']}-{row['end']}\\n")
                    f.write(f"{row['sequence']}\\n")
        """
        pd = _ensure_pandas()

        # Get peaks from browser if not provided
        if peaks is None:
            peaks = self.get_peaks(as_dataframe=True)

        if peaks.empty:
            if as_dataframe:
                return pd.DataFrame(columns=['chrom', 'start', 'end', 'name', 'sequence', 'length'])
            return []

        # Build regions list
        regions = []
        for idx, row in peaks.iterrows():
            regions.append({
                'chrom': row['chrom'],
                'start': int(row['start']),
                'end': int(row['end']),
                'name': f"{row['chrom']}:{row['start']}-{row['end']}"
            })

        # Request sequences
        result = self._post("/api/jupyter/sequences", {
            'regions': regions,
            'strand': strand,
            'extend': extend
        })

        if not result.get('success'):
            raise ValueError(result.get('error', 'Failed to extract sequences'))

        sequences = result.get('sequences', [])

        if as_dataframe:
            if not sequences:
                return pd.DataFrame(columns=['chrom', 'start', 'end', 'name', 'sequence', 'length'])
            return pd.DataFrame(sequences)
        return sequences

    def get_selected_peak_sequences(self, extend: int = 0, strand: str = "+") -> pd.DataFrame:
        """
        Convenience method: get sequences for selected peaks only.

        Args:
            extend: Extend each peak by this many bp on each side
            strand: "+" for forward, "-" for reverse complement

        Returns:
            DataFrame with chrom, start, end, name, sequence, length

        Example:
            # Select peaks in browser, then:
            seqs = client.get_selected_peak_sequences(extend=50)
        """
        peaks = self.get_peaks(selected_only=True)
        return self.get_peak_sequences(peaks, extend=extend, strand=strand)

    # =========================================================================
    # TF Motif Search
    # =========================================================================

    def list_motifs(
        self,
        species: Optional[int] = None,
        tax_group: Optional[str] = None,
        tf_family: Optional[str] = None,
        name_contains: Optional[str] = None,
        as_dataframe: bool = True
    ):
        """
        List available JASPAR motifs with optional filtering.

        Requires pyjaspar: pip install pyjaspar

        Args:
            species: NCBI taxonomy ID (e.g., 7227 for Drosophila melanogaster,
                    9606 for human, 10090 for mouse)
            tax_group: Taxonomic group ('insects', 'vertebrates', 'plants', etc.)
            tf_family: TF family (e.g., 'C2H2 zinc finger factors')
            name_contains: Filter by TF name substring (case-insensitive)
            as_dataframe: Return as pandas DataFrame (default True)

        Returns:
            DataFrame or list of motifs with: matrix_id, name, species, tf_family, length

        Example:
            # List Drosophila motifs
            motifs = client.list_motifs(species=7227)

            # Search for CTCF across all species
            ctcf = client.list_motifs(name_contains="CTCF")
        """
        pd = _ensure_pandas()

        params = {}
        if species is not None:
            params['species'] = species
        if tax_group is not None:
            params['tax_group'] = tax_group
        if tf_family is not None:
            params['tf_family'] = tf_family
        if name_contains is not None:
            params['name_contains'] = name_contains

        result = self._get("/api/jupyter/motifs/list", params=params)

        if not result.get('success'):
            raise ValueError(result.get('error', 'Failed to list motifs'))

        motifs = result.get('motifs', [])

        if as_dataframe:
            if not motifs:
                return pd.DataFrame(columns=['matrix_id', 'name', 'species', 'tf_family', 'length'])
            return pd.DataFrame(motifs)
        return motifs

    def search_motifs(
        self,
        peaks: Optional['pd.DataFrame'] = None,
        motifs: Optional[List[str]] = None,
        motif_ids: Optional[List[str]] = None,
        threshold: float = 0.8,
        extend: int = 0,
        both_strands: bool = True,
        as_dataframe: bool = True
    ):
        """
        Search for TF motifs in peak sequences.

        Searches JASPAR database for named motifs and/or custom-loaded motifs.
        Requires FASTA to be configured with set_fasta().

        Args:
            peaks: DataFrame with chrom, start, end columns (uses all synced peaks if None)
            motifs: List of TF names to search (e.g., ["CTCF", "GAF"])
            motif_ids: List of JASPAR matrix IDs (e.g., ["MA0139.1"])
            threshold: Score threshold 0-1, where 1 = perfect match (default 0.8)
            extend: Extend each peak by this many bp on each side
            both_strands: Search both forward and reverse strands (default True)
            as_dataframe: Return as pandas DataFrame (default True)

        Returns:
            DataFrame or list of hits with columns:
            - region: Region name
            - chrom, region_start, region_end: Region coordinates
            - motif_id, motif_name: Motif identifiers
            - start, end: Genomic coordinates of hit
            - strand: '+' or '-'
            - score: Raw PSSM score
            - rel_score: Relative score (0-1)
            - matched_seq: Matched DNA sequence

        Example:
            # Search for CTCF in all peaks
            hits = client.search_motifs(motifs=["CTCF"], threshold=0.8)

            # Search selected peaks with extended regions
            selected = client.get_peaks(selected_only=True)
            hits = client.search_motifs(peaks=selected, motifs=["GAF", "M1BP"], extend=100)

            # Use custom motif
            client.load_custom_motif("TATA", {'A':[0,95,0,95], 'C':[0,0,0,0], 'G':[0,0,0,0], 'T':[100,5,100,5]})
            hits = client.search_motifs(motifs=["custom:TATA"])
        """
        pd = _ensure_pandas()

        # Build request
        request_data = {
            'threshold': threshold,
            'extend': extend,
            'both_strands': both_strands
        }

        # Add regions if provided
        if peaks is not None:
            regions = []
            for _, row in peaks.iterrows():
                regions.append({
                    'chrom': row['chrom'],
                    'start': int(row['start']),
                    'end': int(row['end']),
                    'name': f"{row['chrom']}:{row['start']}-{row['end']}"
                })
            request_data['regions'] = regions

        # Add motif specifications
        custom_motifs = []
        jaspar_motifs = []

        if motifs:
            for m in motifs:
                if m.startswith('custom:'):
                    custom_motifs.append(m)
                else:
                    jaspar_motifs.append(m)

        if jaspar_motifs:
            request_data['motifs'] = jaspar_motifs
        if motif_ids:
            request_data['motif_ids'] = motif_ids
        if custom_motifs:
            request_data['custom_motifs'] = custom_motifs

        result = self._post("/api/jupyter/motifs/search", request_data)

        if not result.get('success'):
            raise ValueError(result.get('error', 'Failed to search motifs'))

        hits = result.get('hits', [])

        if as_dataframe:
            if not hits:
                return pd.DataFrame(columns=[
                    'region', 'chrom', 'region_start', 'region_end',
                    'motif_id', 'motif_name', 'start', 'end', 'strand',
                    'score', 'rel_score', 'matched_seq'
                ])
            return pd.DataFrame(hits)
        return hits

    def load_custom_motif(self, name: str, pwm: Dict[str, List[float]]) -> dict:
        """
        Load a custom PWM for motif searching.

        Args:
            name: Name for the motif (use "custom:name" in search_motifs)
            pwm: Position Weight Matrix as dict with keys 'A', 'C', 'G', 'T',
                 each containing a list of counts per position.

        Returns:
            dict with success status and motif length

        Example:
            # TATA box motif
            client.load_custom_motif("TATA_box", {
                'A': [0, 95, 0, 95],
                'C': [0, 0, 0, 0],
                'G': [0, 0, 0, 0],
                'T': [100, 5, 100, 5]
            })

            # Then search with it
            hits = client.search_motifs(motifs=["custom:TATA_box"])
        """
        result = self._post("/api/jupyter/motifs/custom", {
            'name': name,
            'counts': pwm
        })

        if not result.get('success'):
            raise ValueError(result.get('error', 'Failed to load motif'))

        return result

    def load_custom_motifs(self, file_path: str, format: str = "auto") -> dict:
        """
        Load motifs from a file.

        Supports JASPAR (.jaspar, .pfm) and MEME (.meme) formats.

        Args:
            file_path: Path to motif file
            format: 'auto' (detect from extension), 'jaspar', or 'meme'

        Returns:
            dict with success status and list of loaded motif names

        Example:
            # Load from JASPAR format file
            client.load_custom_motifs("my_motifs.jaspar")

            # Load from MEME format
            client.load_custom_motifs("motifs.meme", format="meme")

            # Search with loaded motifs
            hits = client.search_motifs(motifs=["custom:CTCF", "custom:GAF"])
        """
        result = self._post("/api/jupyter/motifs/load_file", {
            'file_path': file_path,
            'format': format
        })

        if not result.get('success'):
            raise ValueError(result.get('error', 'Failed to load motifs'))

        return result

    def list_custom_motifs(self, as_dataframe: bool = True):
        """
        List all registered custom motifs.

        Returns:
            DataFrame or list with name and length of each custom motif
        """
        pd = _ensure_pandas()

        result = self._get("/api/jupyter/motifs/custom")

        if not result.get('success'):
            raise ValueError(result.get('error', 'Failed to list custom motifs'))

        motifs = result.get('motifs', [])

        if as_dataframe:
            if not motifs:
                return pd.DataFrame(columns=['name', 'length'])
            return pd.DataFrame(motifs)
        return motifs

    def clear_custom_motifs(self, name: Optional[str] = None) -> dict:
        """
        Remove custom motifs.

        Args:
            name: Specific motif name to remove, or None to list all

        Note: To remove a specific motif, use delete_custom_motif().

        Returns:
            List of current custom motifs
        """
        if name:
            return self.delete_custom_motif(name)
        return self.list_custom_motifs(as_dataframe=False)

    def delete_custom_motif(self, name: str) -> dict:
        """
        Remove a specific custom motif.

        Args:
            name: Name of the motif to remove

        Returns:
            dict with success status
        """
        result = self._delete(f"/api/jupyter/motifs/custom/{name}")

        if not result.get('success'):
            raise ValueError(result.get('error', f'Failed to delete motif {name}'))

        return result

    def get_selection(self, dataset_id: str = None) -> List[str]:
        """Get read IDs selected by user/browser or Python selection commands."""
        params = {'dataset_id': dataset_id} if dataset_id else None
        result = self._get("/api/jupyter/selection", params=params)
        return result.get('read_ids', [])

    def set_jupyter_selection(self, read_ids: List[str], dataset_id: str = None) -> dict:
        """Set the read IDs selected in the live browser from Python/Jupyter."""
        params = {'dataset_id': dataset_id} if dataset_id else None
        return self._post("/api/jupyter/selection", list(read_ids), params=params)
    
    def get_jupyter_state(self) -> dict:
        """Get full Jupyter integration state (for debugging)."""
        return self._get("/api/jupyter/state")
    
    # =========================================================================
    # Headless Mode
    # =========================================================================

    @classmethod
    def headless(cls, bam: str = None, gtf: str = None, fasta: str = None,
                 fire: str = None, dataset: List[str] = None,
                 port: int = None, timeout: int = 30, quiet: bool = True,
                 copilot: str = 'off',
                 **kwargs) -> 'BrowserClient':
        """Start a FiberBrowser server as a subprocess and connect to it.

        Use as a context manager for automatic cleanup::

            with BrowserClient.headless(bam="data.bam", gtf="genes.gtf") as client:
                img = client.render("chr1", 1000000, 1020000)
                img.save("figure.png")

        Args:
            bam: Path to BAM or BigBed file
            gtf: Path to GTF annotation file
            fasta: Path to reference FASTA file
            fire: Path to FIRE BED directory
            dataset: List of additional dataset paths (``PATH:LABEL`` format)
            port: Server port (auto-selected if None)
            timeout: Seconds to wait for server readiness
            quiet: Suppress server stdout/stderr
            copilot: Copilot backend mode passed to the server
                (``off``/``auto``/``mlx``/``ollama``). Defaults to ``off`` —
                headless/Jupyter use doesn't need the natural-language panel, and
                ``off`` avoids the auto-download/spawn that would otherwise block
                startup. Pass ``auto`` to opt back in.

        Returns:
            Connected BrowserClient with ``_headless_proc`` set.
        """
        import subprocess, sys, os, socket, time, atexit

        # Find free port
        if port is None:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(('', 0))
                port = s.getsockname()[1]

        # Build command
        browser_py = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), 'browser.py'
        )
        cmd = [sys.executable, browser_py, '-p', str(port)]
        # Headless/programmatic server: never pop a GUI browser window. (Opening
        # Chrome also fires its own API requests that pollute caches during tests.)
        cmd.append('--no-open')
        if copilot:
            cmd.extend(['--copilot', copilot])
        if bam:
            cmd.extend(['-b', bam])
        if gtf:
            cmd.extend(['-g', gtf])
        if fasta:
            cmd.extend(['-f', fasta])
        if fire:
            cmd.extend(['-r', fire])
        if dataset:
            for ds in dataset:
                cmd.extend(['--dataset', ds])
        if not bam and not dataset:
            cmd.append('--standalone')

        devnull = subprocess.DEVNULL if quiet else None
        import secrets
        token = secrets.token_urlsafe(32)  # this server's access token
        child_env = {**os.environ, "FIBERBROWSER_HEADLESS": "1", "FIBERBROWSER_TOKEN": token}
        proc = subprocess.Popen(cmd, stdout=devnull, stderr=devnull, env=child_env)

        # Register cleanup in case user forgets to call close()
        def _cleanup():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        atexit.register(_cleanup)

        # Poll until server is ready
        url = f"http://localhost:{port}"
        deadline = time.time() + timeout
        last_err = None
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"Server process exited with code {proc.returncode}"
                )
            try:
                r = requests.get(f"{url}/api/status", timeout=2, headers={TOKEN_HEADER: token})
                if r.status_code == 200:
                    break
            except requests.exceptions.RequestException as e:
                last_err = e
            time.sleep(0.3)
        else:
            proc.terminate()
            raise TimeoutError(
                f"Server at {url} did not become ready within {timeout}s. "
                f"Last error: {last_err}"
            )

        client = cls.__new__(cls)
        client.url = url
        client.token = token
        client._session = None
        client._http_session()
        client._headless_proc = proc
        client._atexit_cleanup = _cleanup
        return client

    def close(self):
        """Close the HTTP session and shut down the headless server subprocess (if any)."""
        session = getattr(self, '_session', None)
        if session is not None:
            session.close()
            self._session = None

        proc = getattr(self, '_headless_proc', None)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            self._headless_proc = None

        # Unregister atexit cleanup
        cleanup = getattr(self, '_atexit_cleanup', None)
        if cleanup is not None:
            import atexit
            try:
                atexit.unregister(cleanup)
            except Exception:
                pass
            self._atexit_cleanup = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False

    # =========================================================================
    # Footprint analysis (Binding panel)
    # =========================================================================

    def analyze_footprints(self, chrom: str = None, start: int = None,
                           end: int = None, dataset_id: str = None,
                           read_ids: list = None, footprints: List[dict] = None,
                           dataset_ids: List[str] = None, spanning: Optional[bool] = None,
                           groups: List[dict] = None, max_reads: int = None,
                           read_ids_by_dataset: Dict[str, List[str]] = None,
                           layer: str = None, include_overlap_sizes: bool = True,
                           layers: Optional[Union[str, Sequence[str]]] = None,
                           include_read_analysis: bool = True,
                           auto_motifs: bool = True,
                           custom_motif_names: List[str] = None,
                           motif_track_indices: List[int] = None,
                           custom_pwms: List[dict] = None,
                           motif_threshold: float = 0.8,
                           flank_bp: int = 20,
                           profile_window: int = 500,
                           include_sequences: bool = True,
                           include_motifs: bool = True,
                           include_overlap: bool = True,
                           include_profiles: bool = True,
                           include_vplot: bool = True,
                           include_coocc: bool = True,
                           vplot_size_bin: int = 10,
                           vplot_pos_bin: int = 10,
                           vplot_size_min: int = 10,
                           vplot_size_max: int = 300,
                           vplot_log: bool = True,
                           vplot_smooth: float = 1.0,
                           sample_seed: str = None) -> dict:
        """Run footprint analysis on explicit footprint regions.

        Args:
            footprints: List of dicts with absStart/absEnd/size/readId/datasetId.
                Simple dicts with start/end are also accepted and normalized.
            dataset_id: Single dataset convenience selector.
            dataset_ids: Multiple dataset IDs. Defaults to all loaded datasets
                when dataset_id is omitted.
            read_ids: Optional read ID filter for the selected dataset.
            read_ids_by_dataset: Optional read ID filters keyed by dataset ID.
            sample_seed: Optional seed for reproducible max_reads sampling.
            layer: Optional annotation layer to analyze (e.g. 'tf', 'nuc', 'all_fp').
            layers: Optional layer names for per-layer aggregate profiles.
            include_read_analysis: Master switch for overlap/profile/V-plot/co-occ work.
            include_overlap_sizes: Include raw per-read size arrays. Set false
                for faster histogram-only payloads on high-coverage regions.
            motif_track_indices: Optional backend track indices for loaded custom
                motif tracks to include alongside/instead of JASPAR.
            custom_pwms: Optional list of raw PWM dictionaries to scan without
                first adding them as persistent browser tracks.

        Returns profiles, size histograms, overlap statistics, and optional
        sequence/motif/V-plot/co-occupancy data based on include_* flags.
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        target_dataset_ids = dataset_ids or ([dataset_id] if dataset_id else [])
        default_footprint_dataset_id = target_dataset_ids[0] if target_dataset_ids else None

        def fallback_footprint_dataset_id() -> str:
            nonlocal default_footprint_dataset_id
            if not default_footprint_dataset_id:
                default_footprint_dataset_id = self._default_dataset_id_or_legacy()
            return default_footprint_dataset_id

        normalized_footprints = []
        for i, fp in enumerate(footprints or []):
            if isinstance(fp, dict):
                abs_start = fp.get('absStart', fp.get('abs_start', fp.get('start')))
                abs_end = fp.get('absEnd', fp.get('abs_end', fp.get('end')))
                if abs_start is None or abs_end is None:
                    continue
                normalized_footprints.append({
                    'absStart': int(abs_start),
                    'absEnd': int(abs_end),
                    'size': int(fp.get('size', int(abs_end) - int(abs_start))),
                    'readId': fp.get('readId', fp.get('read_id', f'footprint_{i}')),
                    'datasetId': fp.get('datasetId', fp.get('dataset_id', fallback_footprint_dataset_id())),
                })
            elif isinstance(fp, (list, tuple)) and len(fp) >= 2:
                abs_start, abs_end = int(fp[0]), int(fp[1])
                normalized_footprints.append({
                    'absStart': abs_start,
                    'absEnd': abs_end,
                    'size': int(fp[2]) if len(fp) > 2 else abs_end - abs_start,
                    'readId': f'footprint_{i}',
                    'datasetId': fallback_footprint_dataset_id(),
                })

        params = (
            f"chrom={chrom}&region_start={int(start)}&region_end={int(end)}"
            f"&spanning={self._spanning_param(spanning)}"
        )
        body = {
            'footprints': normalized_footprints,
            'dataset_ids': target_dataset_ids,
            'auto_motifs': auto_motifs,
            'custom_motif_names': custom_motif_names,
            'motif_track_indices': motif_track_indices,
            'custom_pwms': custom_pwms,
            'motif_threshold': motif_threshold,
            'flank_bp': flank_bp,
            'profile_window': profile_window,
            'groups': groups,
            'max_reads': max_reads,
            'sample_seed': sample_seed,
            'include_read_analysis': include_read_analysis,
            'include_sequences': include_sequences,
            'include_motifs': include_motifs,
            'include_overlap': include_overlap,
            'include_overlap_sizes': include_overlap_sizes,
            'include_profiles': include_profiles,
            'include_vplot': include_vplot,
            'include_coocc': include_coocc,
            'vplot_size_bin': vplot_size_bin,
            'vplot_pos_bin': vplot_pos_bin,
            'vplot_size_min': vplot_size_min,
            'vplot_size_max': vplot_size_max,
            'vplot_log': vplot_log,
            'vplot_smooth': vplot_smooth,
        }
        self._add_layer_param(body, layer)
        profile_layers = self._layer_names_list(layers)
        if profile_layers:
            body['layers'] = profile_layers
        # An explicit empty selection (read_ids=[]) scopes to no reads.
        if read_ids_by_dataset is not None:
            body['read_ids_by_dataset'] = read_ids_by_dataset
        elif read_ids is not None:
            body['read_ids_by_dataset'] = {fallback_footprint_dataset_id(): list(read_ids)}
        return self._post(f"/api/footprint/analyze?{params}", body)

    @classmethod
    def format_footprint_cooccurrence_tsv(cls, result: dict,
                                          groups: Sequence[dict],
                                          datasets: Sequence[dict] = None) -> str:
        """Format Binding co-occupancy output as TSV.

        The schema matches the browser's Binding > Co-occupancy
        export and includes per-group counts, pairwise contingency cells,
        odds ratios, raw/FDR-adjusted p values, and the read IDs used for each cell.
        """
        header = [
            "scope", "dataset_id", "dataset_label", "total_reads",
            "group_i", "group_i_name", "group_j", "group_j_name",
            "cell", "n_reads", "odds_ratio", "p_value", "q_value", "read_ids",
        ]
        dataset_labels = {
            str(ds.get("id")): str(ds.get("label") or ds.get("id"))
            for ds in (datasets or [])
            if isinstance(ds, dict) and ds.get("id") is not None
        }
        enabled_groups = [group for group in (groups or []) if group.get("enabled", True)]
        coocc = (result or {}).get("co_occupancy") or {}
        lines = ["\t".join(header)]

        def group_name(index: int) -> str:
            if 0 <= index < len(enabled_groups):
                return str(enabled_groups[index].get("name") or enabled_groups[index].get("id") or index)
            return str(index)

        def read_ids(ids: Any) -> str:
            return ",".join(str(read_id) for read_id in (ids or []))

        for dataset_id, summary in coocc.items():
            if not isinstance(summary, dict):
                continue
            dataset_id = str(dataset_id)
            dataset_label = dataset_labels.get(dataset_id, dataset_id)
            total_reads = int(summary.get("total_reads", 0) or 0)

            for gi, per_group in enumerate(summary.get("per_group") or []):
                if not isinstance(per_group, dict):
                    continue
                for cell, count_key, ids_key in (
                    ("with", "n_with", "ids_with"),
                    ("without", "n_without", "ids_without"),
                ):
                    row = [
                        "single", dataset_id, dataset_label, total_reads,
                        gi, group_name(gi), "", "",
                        cell, int(per_group.get(count_key, 0) or 0), "", "", "",
                        read_ids(per_group.get(ids_key)),
                    ]
                    lines.append("\t".join(cls._tsv_cell(value) for value in row))

            for pair in summary.get("pairs") or []:
                if not isinstance(pair, dict):
                    continue
                gi = int(pair.get("group_i", -1))
                gj = int(pair.get("group_j", -1))
                odds_ratio = pair.get("odds_ratio")
                if isinstance(odds_ratio, (int, float)) and not math.isfinite(float(odds_ratio)):
                    odds_ratio = "inf"
                for cell, count_key, ids_key in (
                    ("both", "n_both", "ids_both"),
                    ("i_only", "n_i_only", "ids_i_only"),
                    ("j_only", "n_j_only", "ids_j_only"),
                    ("neither", "n_neither", "ids_neither"),
                ):
                    row = [
                        "pair", dataset_id, dataset_label, total_reads,
                        gi, group_name(gi), gj, group_name(gj),
                        cell, int(pair.get(count_key, 0) or 0),
                        odds_ratio, pair.get("p_value"), pair.get("q_value", ""), read_ids(pair.get(ids_key)),
                    ]
                    lines.append("\t".join(cls._tsv_cell(value) for value in row))

        return "\n".join(lines) + "\n"

    def save_footprint_cooccurrence_tsv(self, filepath: str, result: dict,
                                        groups: Sequence[dict],
                                        datasets: Sequence[dict] = None) -> str:
        """Write Binding co-occupancy output to a TSV file."""
        text = self.format_footprint_cooccurrence_tsv(result, groups, datasets=datasets)
        with open(filepath, "w", encoding="utf-8") as handle:
            handle.write(text)
        return filepath

    def save_footprint_rules(self, output_dir: str, groups: List[dict] = None,
                             chrom: str = None, start: int = None, end: int = None,
                             dataset_id: str = None, dataset_ids: List[str] = None,
                             spanning: bool = None, bundle_name: str = None,
                             sample_seed: str = None) -> dict:
        """Save saved footprint list (Binding > Saved) definitions as portable rule JSON.

        Rules are portable size/layer/position definitions that can be loaded
        onto other datasets. Use ``save_derived_layers`` only when you need a
        frozen per-read BED/BigBed snapshot for the current datasets.
        """
        state = None
        if groups is None:
            state = self.get_analysis_state()
            groups = state.get("footprint_groups", [])
        if chrom is None or start is None or end is None:
            region = self.get_region()
            chrom = chrom or region["chrom"]
            start = int(start if start is not None else region["start"])
            end = int(end if end is not None else region["end"])
        target_dataset_ids = dataset_ids or ([dataset_id] if dataset_id else None)
        if target_dataset_ids is None:
            state = state or self.get_analysis_state()
            manifest_datasets = (state.get("manifest") or {}).get("datasets") or []
            target_dataset_ids = [d.get("id") for d in manifest_datasets if d.get("id")] or None
        if spanning is None:
            state = state or self.get_analysis_state()
            spanning = (state.get("reproducibility") or {}).get("spanning_only")
        if sample_seed is None:
            state = state or self.get_analysis_state()
            sample_seed = (state.get("reproducibility") or {}).get("analysis_sample_seed")

        return self._post("/api/footprint/rules/save", {
            "groups": groups,
            "output_dir": output_dir,
            "bundle_name": bundle_name,
            "chrom": chrom,
            "start": int(start),
            "end": int(end),
            "spanning": spanning,
            "dataset_ids": target_dataset_ids,
            "sample_seed": sample_seed,
        })

    def load_footprint_rules(self, path: str, apply: bool = True,
                             append: bool = False) -> dict:
        """Load portable saved footprint list (Binding > Saved) rules from JSON.

        ``.fiberlayer-rules.json`` is the primary format. Legacy
        ``.fiberlayers.json`` manifests are converted back into portable rules.
        When ``apply`` is true, rules are queued into the live browser cart.
        """
        result = self._post("/api/footprint/rules/load", {"path": path})
        groups = result.get("groups") if isinstance(result, dict) else None
        if apply and result.get("success") and isinstance(groups, list):
            if append:
                existing = self.get_footprint_rules()
                imported = [{**group, "id": str(uuid.uuid4())} for group in groups]
                groups_to_apply = existing + imported
            else:
                groups_to_apply = groups
            result["applied"] = self.set_footprint_rules(groups_to_apply)
        return result

    def reload_footprint_rules(self, path: str, **kwargs) -> dict:
        """Alias for ``load_footprint_rules``."""
        return self.load_footprint_rules(path, **kwargs)

    def import_footprint_rules(self, path: str, **kwargs) -> dict:
        """Alias for ``load_footprint_rules``."""
        return self.load_footprint_rules(path, **kwargs)

    def save_fiberlayer_rules(self, *args, **kwargs) -> dict:
        """Alias for portable rule JSON; prefer over materialized layer bundles."""
        return self.save_footprint_rules(*args, **kwargs)

    def load_fiberlayer_rules(self, path: str, **kwargs) -> dict:
        """Alias for portable saved-footprint rule JSON loading."""
        return self.load_footprint_rules(path, **kwargs)

    def reload_fiberlayer_rules(self, path: str, **kwargs) -> dict:
        """Alias for portable saved-footprint rule JSON loading."""
        return self.load_footprint_rules(path, **kwargs)

    def save_derived_layers(self, output_dir: str, groups: List[dict] = None,
                            chrom: str = None, start: int = None, end: int = None,
                            dataset_id: str = None, dataset_ids: List[str] = None,
                            spanning: bool = None, bundle_name: str = None,
                            include_disabled: bool = False,
                            read_ids_by_dataset: Dict[str, List[str]] = None,
                            max_reads: int = None,
                            sample_seed: str = None) -> dict:
        """Save footprint cart definitions as materialized `.fiberlayers` bundles.

        If `groups` is omitted, uses the browser-synced saved footprint list (Binding > Saved)
        (`get_analysis_state()["footprint_groups"]`). The backend writes one
        bundle per dataset and immediately registers any generated BigBeds with
        the live browser session. For portable reusable definitions, prefer
        ``save_footprint_rules``.
        """
        settings = None
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        if groups is None:
            settings = self.get_analysis_state()
            groups = settings.get("footprint_groups", [])
        target_dataset_ids = dataset_ids or ([dataset_id] if dataset_id else None)
        if not target_dataset_ids:
            settings = settings or self.get_analysis_state()
            manifest_datasets = (settings.get("manifest") or {}).get("datasets") or []
            target_dataset_ids = [d.get("id") for d in manifest_datasets if d.get("id")] or []
        if spanning is None:
            settings = settings or self.get_analysis_state()
            repro = (settings.get("reproducibility") or {})
            spanning_value = repro.get("spanning_only")
            if spanning_value is None:
                spanning_value = self.get_browser_settings().get("spanning_only")
            spanning = bool(spanning_value)
        if sample_seed is None:
            settings = settings or self.get_analysis_state()
            repro = (settings.get("reproducibility") or {})
            sample_seed = repro.get("analysis_sample_seed")
            if sample_seed is None:
                sample_seed = self.get_browser_settings().get("analysis_sample_seed")

        params = {
            "chrom": chrom,
            "region_start": int(start),
            "region_end": int(end),
            "spanning": self._spanning_param(spanning),
        }
        body = {
            "dataset_ids": target_dataset_ids,
            "groups": groups,
            "output_dir": output_dir,
            "bundle_name": bundle_name,
            "include_disabled": include_disabled,
            "read_ids_by_dataset": read_ids_by_dataset,
            "max_reads": max_reads,
            "sample_seed": sample_seed,
        }
        return self._post("/api/footprint/derived_layers/export", body, params=params)

    def load_derived_layers(self, path: str, dataset_id: str = None,
                            dataset_ids: List[str] = None) -> dict:
        """Load a saved `.fiberlayers` bundle into matching loaded datasets.

        `path` may be the `.fiberlayers.json` manifest, `.fiberlayers.bb`
        BigBed, or local `.fiberlayers.bed` fallback. If dataset IDs are
        omitted, the backend tries all loaded datasets and attaches only where
        the bundle source matches.
        """
        target_dataset_ids = dataset_ids or ([dataset_id] if dataset_id else None)
        return self._post("/api/footprint/derived_layers/load", {
            "path": path,
            "dataset_ids": target_dataset_ids,
        })

    def auto_cull_clusters(self, chrom: str = None, start: int = None,
                           end: int = None, assignments: dict = None,
                           peak_regions: list = None, dataset_ids: list = None,
                           spanning: Optional[bool] = None,
                           subnucleosomal_threshold: int = 90,
                           accessibility_threshold: float = 0.5,
                           min_fraction: float = 0.05,
                           max_cosine_similarity: float = 0.95,
                           sample_seed: str = None,
                           cluster_feature_rules: Sequence[dict] = None) -> dict:
        """Auto-cull low-abundance and similar clusters.

        Args:
            assignments: Current cluster assignments {ds_id: {read_id: cluster}}
            peak_regions: List of peak region dicts
            min_fraction: Clusters below this fraction are culled
            max_cosine_similarity: Clusters more similar than this are merged
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        body = {
            'current_assignments': assignments or {},
            'peak_regions': peak_regions or [],
            'dataset_ids': dataset_ids or [],
            'subnucleosomal_threshold': subnucleosomal_threshold,
            'accessibility_threshold': accessibility_threshold,
            'min_fraction': min_fraction,
            'max_cosine_similarity': max_cosine_similarity,
        }
        if sample_seed:
            body['sample_seed'] = str(sample_seed)
        rules = self._cluster_feature_rules_for_regions(peak_regions or [], cluster_feature_rules)
        if rules:
            body['cluster_feature_rules'] = rules
        return self._post("/api/auto_cull_clusters", data=body, params=params)

    def detect_peaks(self, chrom: str = None, start: int = None,
                     end: int = None, signal_source: str = 'accessibility',
                     threshold_strong: float = 0.50, threshold_medium: float = 0.30,
                     threshold_weak: float = 0.15, threshold_rare: float = 0.08,
                     min_width: int = 80, return_signal: bool = False) -> dict:
        """Auto-detect peaks from signal tracks.

        Args:
            signal_source: One of 'accessibility', 'fire', 'tf_density',
                'tf_layer', 'nuc_layer', 'm6a', 'm5c', 'deam', or
                'track:{idx}'. Same options as scan_peaks; legacy 'msp'
                is accepted as a FIRE alias. Modification
                sources (m6a/m5c/deam) report per-base mark density /
                read coverage.
            threshold_*: Layer thresholds
            return_signal: Include downsampled signal for visualization
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = f"chrom={chrom}&start={int(start)}&end={int(end)}"
        body = {
            'signal_source': signal_source,
            'threshold_strong': threshold_strong,
            'threshold_medium': threshold_medium,
            'threshold_weak': threshold_weak,
            'threshold_rare': threshold_rare,
            'min_width': min_width,
            'return_signal': return_signal,
        }
        # Source-based detection is the peak scan; /api/detect_peaks takes a
        # ready signal array (see detect_signal_peaks).
        return self._post(f"/api/scan_peaks?{params}", body)

    def detect_signal_peaks(self, signal: Sequence[float],
                            chrom: str, start: int, end: int,
                            label: str = "",
                            min_distance: int = 100,
                            min_width: int = 80,
                            threshold_pct: int = 50,
                            threshold_value: float = None) -> dict:
        """Detect peaks from an arbitrary numeric signal array.

        This mirrors the generic frontend helper used for BigWig, annotation,
        and metaprofile-derived signals.
        """
        body = {
            'signal': list(signal),
            'chrom': chrom,
            'start': int(start),
            'end': int(end),
            'label': label,
            'min_distance_bp': int(min_distance),
            'min_width_bp': int(min_width),
            'threshold_percentile': int(threshold_pct),
        }
        if threshold_value is not None:
            body['threshold_value'] = float(threshold_value)
        return self._post("/api/detect_peaks", body)

    def get_compact_reads(self, chrom: str = None, start: int = None,
                          end: int = None, dataset_id: str = None,
                          spanning: Optional[bool] = None, include_methylation: bool = True,
                          include_layers: bool = False,
                          layer_names: Optional[Union[str, Sequence[str]]] = None,
                          include_cigar: bool = False,
                          min_fp_quality: Optional[int] = None,
                          min_footprints: Optional[int] = None,
                          max_reads: int = 500,
                          fill_gap_size: int = None,
                          infer_legacy_layers: Optional[bool] = None,
                          legacy_nuc_min_size: Optional[int] = None,
                          sample_seed: str = None,
                          include_duplicates: Optional[bool] = None,
                          include_qcfail: Optional[bool] = None,
                          hide_uncalled: Optional[bool] = None) -> list:
        """Get compact read data with intervals and per-type modification marks.

        Args:
            min_fp_quality: Minimum nq quality score (0-255). Footprints below
                this threshold are hidden. None: the client's read policy, else
                no gate; 0 turns a policy's gate off for this call.
            min_footprints: Minimum footprint count per read (-1: "All reads,
                including uncalled", as the browser's Min footprints).
            include_duplicates, include_qcfail, hide_uncalled: The read track's
                toggles (default: the client's read policy, else the browser's
                defaults: duplicates, QC-fail and uncalled reads hidden).
            include_methylation: Include per-base modification marks parsed from
                BAM MM/ML (split by mod code: A+a → m6A, C+m → 5mC, u / ChEBI
                55797 → deam) and, for DAF-seq, IUPAC R/Y codes or ref mismatches.
            include_layers: Include all display annotation layers (TF/Nuc/FIRE/etc.).
                Leave false for lean interval-only reads.
            layer_names: Optional layer name or list of names to load selectively.
                Passing this implies include_layers=True; use e.g. ['tf'] to avoid
                loading every companion BigBed/layer.
            include_cigar: Include CIGAR events (mismatches, indels).
            max_reads: Maximum display reads (sampled from working set).
            infer_legacy_layers: Infer TF/nuc/FIRE from legacy footprint-only
                datasets. ``None`` uses the browser/backend default.
            legacy_nuc_min_size: Footprint size cutoff for inferred nucs.
            sample_seed: Optional seed for reproducible sampling paths.

        Returns:
            list of dicts with keys:
                'id'            — read name
                'intervals'     — [[start, end, size], ...] (size<0 = gap)
                'methyl'        — legacy position-only union (back-compat)
                'methyl_m6a'    — m6A positions from MM/ML A+a or _m6a.bb
                'methyl_m5c'    — 5mC positions from MM/ML C+m or _m5c.bb
                'deam'          — [[pos, blockMod], ...] DAF deamination events.
                                  blockMod 0 = R (GA-dea), 1 = Y (CT-dea)
                'fire'          — [[s, e, q], ...] FIRE intervals (legacy as/al/aq)
                'layers'        — {layer_name: {intervals, qualities, quality_names}}
                                  from v3 BAMs or BED12+N BigBeds
                'qualities'     — per-footprint nq (primary layer)
                'cigar'         — CIGAR events (when include_cigar=True)
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning),
                  'include_methylation': str(include_methylation).lower(),
                  'include_cigar': str(include_cigar).lower(),
                  'max_reads': max_reads}
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        if dataset_id:
            params['dataset_id'] = dataset_id
        layer_names_param = self._layer_names_param(layer_names)
        if layer_names_param:
            params['include_layers'] = 'true'
            params['layer_names'] = layer_names_param
        elif include_layers:
            params['include_layers'] = 'true'
        if min_fp_quality is not None:
            # An explicit value (0 too) wins over the client's read policy.
            params['min_fp_quality'] = int(min_fp_quality)
        if min_footprints is not None:
            params['min_footprints'] = int(min_footprints)
        self._add_read_policy_params(params, include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                                     hide_uncalled=hide_uncalled, min_footprints=min_footprints)
        if fill_gap_size is not None:
            params['fill_gap_size'] = fill_gap_size
        if infer_legacy_layers is not None:
            params['infer_legacy_layers'] = str(bool(infer_legacy_layers)).lower()
        if legacy_nuc_min_size is not None:
            params['legacy_nuc_min_size'] = int(legacy_nuc_min_size)
        resp = self._get('/api/reads/compact', params=params)
        return resp.get('reads', [])

    # ---------- Modification-focused convenience methods ----------
    #
    # Thin wrappers over get_compact_reads / scan_peaks / scan_and_cluster
    # that pre-select the per-type field (methyl_m6a / methyl_m5c / deam) so
    # notebooks don't have to know which field corresponds to which mod.
    # All of them accept the same `chrom/start/end/dataset_id/spanning`
    # kwargs as their non-mod counterparts.

    _MOD_FIELD = {'m6a': 'methyl_m6a', 'm5c': 'methyl_m5c', 'deam': 'deam'}

    def get_available_mods(self, dataset_id: str = None) -> Dict[str, bool]:
        """Report which modification layers the backend has detected.

        Returns a dict like ``{'m6a': True, 'm5c': False, 'deam': True}``
        aggregated across loaded datasets (union) or for a single dataset
        when ``dataset_id`` is set. Handy as a first-query gate so scripts
        don't call scan_mod_peaks('m5c') on data that doesn't carry 5mC.
        """
        datasets = self._get('/api/datasets').get('datasets', [])
        if dataset_id:
            datasets = [d for d in datasets if d.get('id') == dataset_id]
        present = {'m6a': False, 'm5c': False, 'deam': False}
        for d in datasets:
            layers = d.get('available_layers') or {}
            for k in present:
                if layers.get(k):
                    present[k] = True
            # Legacy `mod` key maps to m6a in this codebase.
            if layers.get('mod'):
                present['m6a'] = True
        return present

    def get_modifications(self, mod_type: str = 'm6a',
                          chrom: str = None, start: int = None, end: int = None,
                          dataset_id: str = None, spanning: Optional[bool] = None,
                          min_footprints: Optional[int] = None, max_reads: int = 500,
                          read_ids: List[str] = None,
                          sample_seed: str = None) -> Dict[str, list]:
        """Return per-read modification positions for the current viewport.

        Args:
            mod_type: 'm6a' | 'm5c' | 'deam'.
            read_ids: Optional list of read IDs to restrict the return to.
            sample_seed: Optional seed for reproducible display sampling.

        Returns:
            Dict ``{read_id: positions}``. For m6a/m5c the positions are
            flat region-relative ints. For deam they are ``[[pos, blockMod],
            ...]`` pairs — ``blockMod 0 = R (GA-deamination)``, ``1 = Y
            (CT-deamination)``. Empty dict when no reads carry the layer.

        Example::

            # Only reads with ≥50 m6a marks
            m6a = b.get_modifications('m6a')
            heavy = {rid: pos for rid, pos in m6a.items() if len(pos) >= 50}
        """
        if mod_type not in self._MOD_FIELD:
            raise ValueError(f"mod_type must be one of {list(self._MOD_FIELD)}")
        field = self._MOD_FIELD[mod_type]
        reads = self.get_compact_reads(chrom=chrom, start=start, end=end,
                                       dataset_id=dataset_id, spanning=spanning,
                                       include_methylation=True,
                                       min_footprints=min_footprints,
                                       max_reads=max_reads,
                                       sample_seed=sample_seed)
        # An explicit empty selection (read_ids=[]) matches no reads.
        allowed = set(read_ids) if read_ids is not None else None
        out: Dict[str, list] = {}
        for r in reads:
            rid = r.get('id')
            if allowed is not None and rid not in allowed:
                continue
            data = r.get(field)
            if not data:
                continue
            out[rid] = data
        return out

    def get_deam_by_strand(self, strand: str,
                           chrom: str = None, start: int = None, end: int = None,
                           dataset_id: str = None, spanning: Optional[bool] = None,
                           **kwargs) -> Dict[str, List[int]]:
        """Deamination positions filtered to a single strand flavor.

        Args:
            strand: ``'R'`` / ``'GA'`` = GA-deamination (``blockMod=0``),
                    ``'Y'`` / ``'CT'`` = CT-deamination (``blockMod=1``).

        Returns:
            Dict ``{read_id: [pos, pos, ...]}`` — the blockMod dim has been
            filtered out, so each value is a flat position list. Useful for
            per-strand density heatmaps or strand-specific clustering.
        """
        key = strand.upper()
        if key in ('R', 'GA', 'GA-DEA', '0'):
            target = 0
        elif key in ('Y', 'CT', 'CT-DEA', '1'):
            target = 1
        else:
            raise ValueError(f"strand must be R/Y or GA/CT (got {strand!r})")
        raw = self.get_modifications('deam', chrom=chrom, start=start, end=end,
                                     dataset_id=dataset_id, spanning=spanning,
                                     **kwargs)
        out: Dict[str, List[int]] = {}
        for rid, events in raw.items():
            positions = [ev[0] for ev in events if len(ev) > 1 and ev[1] == target]
            if positions:
                out[rid] = positions
        return out

    def count_modifications(self, mod_type: str = 'm6a',
                            chrom: str = None, start: int = None, end: int = None,
                            dataset_id: str = None, spanning: Optional[bool] = None,
                            **kwargs) -> Dict[str, int]:
        """Per-read mark count for the given modification type.

        Returns ``{read_id: count}``. For ``deam`` the count is total events
        regardless of strand — use ``get_deam_by_strand`` if you need per-
        strand counts. Empty dict when the layer is not present.
        """
        data = self.get_modifications(mod_type, chrom=chrom, start=start, end=end,
                                      dataset_id=dataset_id, spanning=spanning,
                                      **kwargs)
        return {rid: len(marks) for rid, marks in data.items()}

    def scan_mod_peaks(self, mod_type: str = 'm6a',
                       chrom: str = None, start: int = None, end: int = None,
                       dataset_id: str = None, spanning: Optional[bool] = None,
                       **kwargs) -> dict:
        """Peak-call on per-base modification density.

        Thin wrapper over :meth:`scan_peaks` with ``signal_source`` preset
        to the right mod type. Signal is mark_count / read_coverage at
        each base.
        """
        if mod_type not in self._MOD_FIELD:
            raise ValueError(f"mod_type must be one of {list(self._MOD_FIELD)}")
        return self.scan_peaks(chrom=chrom, start=start, end=end,
                               dataset_id=dataset_id, spanning=spanning,
                               signal_source=mod_type, **kwargs)

    def cluster_by_mod(self, mod_type: str = 'm6a', k: int = 5,
                       method: str = 'kmeans',
                       chrom: str = None, start: int = None, end: int = None,
                       spanning: Optional[bool] = None, **kwargs) -> dict:
        """Scan peaks on modification density, then cluster reads by them.

        Shortcut for :meth:`scan_and_cluster` with the signal source wired
        to m6a / m5c / deam. Resulting cluster patterns are binary
        presence-vectors over the detected mod-density peaks.
        """
        if mod_type not in self._MOD_FIELD:
            raise ValueError(f"mod_type must be one of {list(self._MOD_FIELD)}")
        return self.scan_and_cluster(k=k, method=method, signal_source=mod_type,
                                     chrom=chrom, start=start, end=end,
                                     spanning=spanning, **kwargs)

    # ---------- Per-interval quality access + filtering ----------
    #
    # Each annotation layer exposes a `qualities` / `quality_names` pair on
    # every read (see get_compact_reads). These helpers project that shape
    # so notebooks don't have to hunt through a nested dict.

    def get_interval_qualities(self, layer: str, quality_name: str = None,
                               chrom: str = None, start: int = None, end: int = None,
                               dataset_id: str = None, spanning: Optional[bool] = None,
                               max_reads: int = 500,
                               read_ids: List[str] = None,
                               sample_seed: str = None) -> Dict[str, list]:
        """Pull per-interval quality arrays for one layer.

        Canonical quality dims by layer:
            nuc:  ``nq`` (call), ``lq`` / ``rq`` (left/right edge confidence)
            tf:   ``tq`` (significance), ``el`` / ``er`` (left/right edge)
            fire: ``aq`` (FIRE precision; aliases legacy internal MSP layers)
            m6a / m5c: per-base ``ml`` (if the BigBed carries blockMl)

        Args:
            layer: Layer name (``'nuc'``, ``'tf'``, ``'fire'``, ...).
                ``'fire'`` aliases older internal ``'msp'`` layers.
            quality_name: Which quality dim to return. Omit to get the full
                dict ``{quality_name: [values_for_interval_0, ...], ...}``.
            sample_seed: Optional seed for reproducible display sampling.

        Returns:
            When ``quality_name`` is set, ``{read_id: [v0, v1, ...]}`` —
            one value per interval in ``read.layers[layer].intervals``.
            When omitted, ``{read_id: {quality_name: [vals], ...}}``.
            Reads with no data for that layer are omitted.
        """
        reads = self.get_compact_reads(chrom=chrom, start=start, end=end,
                                       dataset_id=dataset_id, spanning=spanning,
                                       max_reads=max_reads,
                                       layer_names=[layer],
                                       sample_seed=sample_seed)
        # An explicit empty selection (read_ids=[]) matches no reads.
        allowed = set(read_ids) if read_ids is not None else None
        out: Dict[str, Any] = {}
        for r in reads:
            rid = r.get('id')
            if allowed is not None and rid not in allowed:
                continue
            layers = r.get('layers') or {}
            layer_data = layers.get(layer)
            if not layer_data and layer == 'fire':
                layer_data = layers.get('msp')
            elif not layer_data and layer == 'msp':
                layer_data = layers.get('fire')
            if not layer_data:
                continue
            qnames = layer_data.get('quality_names') or []
            quals = layer_data.get('qualities') or []
            if not qnames or not quals:
                continue
            if quality_name is None:
                out[rid] = {qn: list(quals[i]) for i, qn in enumerate(qnames)
                            if i < len(quals)}
            else:
                if quality_name not in qnames:
                    continue
                idx = qnames.index(quality_name)
                if idx >= len(quals):
                    continue
                out[rid] = list(quals[idx])
        return out

    def filter_reads_by_quality(self, layer: str, quality_name: str,
                                min: Optional[int] = None,
                                max: Optional[int] = None,
                                mode: str = 'any',
                                chrom: str = None, start: int = None, end: int = None,
                                dataset_id: str = None, spanning: Optional[bool] = None,
                                max_reads: int = 500,
                                sample_seed: str = None) -> List[str]:
        """Return read IDs whose layer intervals pass a quality gate.

        Args:
            layer: ``'nuc'``, ``'tf'``, ``'fire'``, or a custom layer name.
                ``'fire'`` aliases older internal ``'msp'`` layers.
            quality_name: Which quality dim to test (see get_interval_qualities
                for the canonical set).
            min, max: Byte-scale bounds (0-255). Both inclusive. At least
                one must be supplied.
            mode: ``'any'`` — read passes if ANY interval clears the gate.
                ``'all'`` — read passes only if EVERY interval does. Use
                ``'all'`` for conservative read-level filters like "this
                TF footprint set is uniformly high-confidence".

        Returns:
            List of read_ids that pass. Empty when the layer / quality dim
            isn't present.

        Example::

            # FIRE reads where every call clears 0.9 precision
            fire_reads = b.filter_reads_by_quality('fire', 'aq', min=230, mode='all')

            # Any TF footprint on this read has high edge confidence
            clean_tf = b.filter_reads_by_quality('tf', 'el', min=200, mode='any')
        """
        if min is None and max is None:
            raise ValueError("Supply at least one of min, max")
        if mode not in ('any', 'all'):
            raise ValueError(f"mode must be 'any' or 'all' (got {mode!r})")
        per_read = self.get_interval_qualities(
            layer=layer, quality_name=quality_name,
            chrom=chrom, start=start, end=end,
            dataset_id=dataset_id, spanning=spanning, max_reads=max_reads,
            sample_seed=sample_seed,
        )
        passing: List[str] = []
        for rid, vals in per_read.items():
            if not vals:
                continue
            def _ok(v: int) -> bool:
                if min is not None and v < min:
                    return False
                if max is not None and v > max:
                    return False
                return True
            if mode == 'any':
                if any(_ok(v) for v in vals):
                    passing.append(rid)
            else:  # 'all'
                if all(_ok(v) for v in vals):
                    passing.append(rid)
        return passing

    @classmethod
    def _quality_filter_payload(cls, filters: Sequence[dict]) -> List[dict]:
        """Normalize UI/Python quality filter dictionaries for the backend."""
        payload = []
        for filt in filters or []:
            if not filt:
                continue
            layer = filt.get("layer", "*")
            quality_name = filt.get("quality_name", filt.get("qualityName", "nq"))
            min_value = filt.get("min_value", filt.get("minValue", 0))
            enabled = filt.get("enabled", True)
            if not enabled:
                continue
            normalized_layer = (
                "*" if str(layer or "*").strip() == "*"
                else cls._normalize_annotation_layer(layer)
            )
            payload.append({
                "layer": str(normalized_layer or "*"),
                "quality_name": str(quality_name or "nq"),
                "min_value": int(min_value or 0),
            })
        return payload

    def get_quality_filters(self) -> List[dict]:
        """Return active backend interval-quality filters."""
        return self._get("/api/quality_filters").get("filters", [])

    def set_quality_filters(self, filters: Sequence[dict]) -> dict:
        """
        Set backend quality filters used by working sets and analyses.

        Filters accept either API-style keys (``quality_name``, ``min_value``)
        or UI-style keys (``qualityName``, ``minValue``). Disabled filters are
        dropped. Use ``clear_quality_filters()`` to disable all filters.
        """
        return self._post("/api/quality_filters", {
            "filters": self._quality_filter_payload(filters),
        })

    def add_quality_filter(self, layer: str, quality_name: str,
                           min_value: int, replace: bool = False) -> dict:
        """Append one backend quality filter, optionally replacing all existing filters."""
        filters = [] if replace else self.get_quality_filters()
        filters.append({
            "layer": layer,
            "quality_name": quality_name,
            "min_value": int(min_value),
        })
        return self.set_quality_filters(filters)

    def clear_quality_filters(self) -> dict:
        """Disable all backend interval-quality filters."""
        return self.set_quality_filters([])

    def get_quality_impact(self, chrom: str = None, start: int = None, end: int = None,
                           filters: Sequence[dict] = None,
                           dataset_ids: Sequence[str] = None) -> dict:
        """What each quality filter keeps in a region, and which scores the data carries.

        Returns ``{"filters": [{layer, quality_name, min_value, total, kept, layers}],
        "available": {layer: [quality names]}}``. ``filters`` defaults to the
        active ones; the region defaults to the browser's view. Skipped (empty)
        beyond 2 Mb.
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region["chrom"], region["start"], region["end"]
        active = self.get_quality_filters() if filters is None else self._quality_filter_payload(filters)
        return self._post("/api/quality/impact", {
            "chrom": chrom, "start": int(start), "end": int(end),
            "filters": active,
            **({"dataset_ids": list(dataset_ids)} if dataset_ids else {}),
        })

    def set_class_support(self, min_value: Optional[int], layers: Sequence[str] = None,
                          chrom: str = None, start: int = None, end: int = None) -> dict:
        """Filter footprint-class calls by class support (q0, 0-255); ``None`` turns it off.

        The same setting as Class support in the toolbar's Quality group.
        ``layers`` defaults to every layer that carries q0 in the region
        (plus any already filtered); other quality filters are kept.
        """
        current = [f for f in self.get_quality_filters() if f.get("quality_name") != "q0"]
        if min_value is None or int(min_value) <= 0:
            return self.set_quality_filters(current)
        if layers is None:
            impact = self.get_quality_impact(chrom, start, end, filters=[])
            layers = sorted({layer for layer, names in impact.get("available", {}).items() if "q0" in names}
                            | {f["layer"] for f in self.get_quality_filters() if f.get("quality_name") == "q0"})
        if not layers:
            raise ValueError("No layer in this region carries class support (q0); pass layers= explicitly")
        return self.set_quality_filters(current + [
            {"layer": layer, "quality_name": "q0", "min_value": int(min_value)} for layer in layers
        ])

    def get_coverage(self, chrom: str = None, start: int = None,
                     end: int = None, dataset_id: str = None,
                     bins: int = 500,
                     include_duplicates: Optional[bool] = None,
                     include_qcfail: Optional[bool] = None,
                     hide_uncalled: Optional[bool] = None,
                     strand: Optional[str] = None) -> list:
        """Get per-bin read coverage for a region.

        ``include_duplicates`` / ``include_qcfail`` / ``hide_uncalled`` are the
        read track's toggles (default: the client's read policy). ``strand``:
        a DAF panel's strand ('CT' / 'GA'): only that strand's reads count.

        Returns list of coverage values.
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'bins': bins}
        if dataset_id:
            params['dataset_id'] = dataset_id
        self._add_read_policy_params(params, include_quality=False, include_duplicates=include_duplicates,
                                     include_qcfail=include_qcfail, hide_uncalled=hide_uncalled)
        if strand:
            params['strand'] = str(strand).upper()
        resp = self._get('/api/coverage', params=params)
        return resp.get('coverage', [])

    # =========================================================================
    # Co-Accessibility (extended)
    # =========================================================================

    def get_coacc_image(self, chrom: str = None, start: int = None,
                        end: int = None, normalization: str = 'oe',
                        scaling: str = 'linear', colormap: str = 'fall',
                        bin_size: int = 0, min_coverage: int = 20,
                        signal_type: str = 'accessibility',
                        dataset_id: str = None,
                        dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                        layer: str = None,
                        read_ids: List[str] = None,
                        read_ids_by_dataset: Dict[str, List[str]] = None,
                        sample_seed: str = None) -> 'PILImage.Image':
        """Get co-accessibility matrix as a PIL Image (heatmap).

        Returns:
            PIL Image of the co-accessibility heatmap
        """
        from PIL import Image as PILImageMod
        import io as _io

        content = self.get_coacc_matrix_png(
            chrom=chrom,
            start=start,
            end=end,
            normalization=normalization,
            scaling=scaling,
            colormap=colormap,
            bin_size=bin_size,
            min_coverage=min_coverage,
            signal_type=signal_type,
            dataset_id=dataset_id,
            dataset_ids=dataset_ids,
            layer=layer,
            read_ids=read_ids,
            read_ids_by_dataset=read_ids_by_dataset,
            sample_seed=sample_seed,
        )
        return PILImageMod.open(_io.BytesIO(content))

    # =========================================================================
    # Annotation Management
    # =========================================================================

    def list_annotations(self) -> list:
        """List loaded annotation files."""
        resp = self._get('/api/annotations/files')
        return resp.get('files', [])

    def get_annotation_files(self) -> list:
        """Alias matching the frontend API name for loaded annotation files."""
        return self.list_annotations()

    def add_annotation(self, path: str, label: str = None,
                       dataset_ids: List[str] = None) -> dict:
        """Add an annotation file (BED, BigBed, etc.)."""
        body = {'path': path}
        if label:
            body['label'] = label
        if dataset_ids:
            body['dataset_ids'] = dataset_ids
        return self._post('/api/annotations/add', body)

    def add_annotation_file(self, path: str, label: str = None,
                            dataset_ids: List[str] = None) -> dict:
        """Alias matching the frontend API name for adding annotation files."""
        return self.add_annotation(path, label, dataset_ids)

    def activate_annotation(self, file_id: str) -> dict:
        """Activate an annotation file for display."""
        return self._post('/api/annotations/activate', {'file_id': file_id})

    def activate_annotation_file(self, file_id: str) -> dict:
        """Alias matching the frontend API name for activating annotations."""
        return self.activate_annotation(file_id)

    def get_annotation_profile(self, chrom: str = None, start: int = None,
                               end: int = None, file_id: str = None,
                               dataset_id: str = None,
                               annotation_types: Optional[Union[str, Sequence[str]]] = None,
                               bins: int = 500) -> dict:
        """Get annotation density profile for a region.

        ``file_id`` is retained for backward compatibility but the current API
        profiles all active annotation files and filters by annotation_types.
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {
            'chrom': chrom,
            'start': int(start),
            'end': int(end),
            'bins': int(bins),
        }
        if dataset_id:
            params['dataset_id'] = dataset_id
        type_names = self._comma_param(annotation_types)
        if type_names:
            params['annotation_types'] = type_names
        return self._get('/api/annotations/profile', params=params)

    # =========================================================================
    # Multi-Region Compilation
    # =========================================================================

    def compile_regions(self, regions: list, dataset_id: str = None,
                        spanning: Optional[bool] = None, max_reads_per_region: int = 200,
                        anchor: str = 'center', target_width: int = None,
                        sample_seed: str = None,
                        include_deam_opportunities: bool = False) -> dict:
        """Compile reads from multiple genomic regions into a single normalized view.

        Fetches reads from each region, re-centers them to a common coordinate
        system, and returns combined compact reads suitable for clustering,
        analysis, or rendering.

        Args:
            regions: List of region dicts or tuples. Accepted formats:
                - ``[{'chrom': 'chr1', 'start': 1000, 'end': 2000, 'label': 'Gene X'}, ...]``
                - ``[('chr1', 1000, 2000), ...]``
                - ``[('chr1', 1000, 2000, 'Gene X'), ...]``
            dataset_id: Specific dataset (default: all datasets)
            spanning: Only include spanning reads (None: the client's read policy, else off)
            max_reads_per_region: Max reads per region (downsampled)
            anchor: Alignment mode: 'center' (default), 'start', or 'end'
            target_width: Normalize all regions to this bp width (default: max region width)
            sample_seed: Optional seed for reproducible per-region sampling
            include_deam_opportunities: Include aligned possible C/G sites and
                explicit DAF events for strand-consensus review

        Returns:
            dict with 'reads' (compiled compact reads), 'regions' (metadata),
            'n_reads', 'n_regions', 'target_width'

        Example::

            # Compile reads from 3 promoters
            regions = [
                {'chrom': 'chr1', 'start': 1000, 'end': 5000, 'label': 'GeneA'},
                {'chrom': 'chr2', 'start': 50000, 'end': 54000, 'label': 'GeneB'},
                {'chrom': 'chr5', 'start': 80000, 'end': 84000, 'label': 'GeneC'},
            ]
            result = b.compile_regions(regions)

            # Render the compiled view
            b.render_compiled(regions, show_mods=True, sort_by='kmeans')
        """
        # Normalize region format
        normalized = []
        for r in regions:
            if isinstance(r, (list, tuple)):
                d = {'chrom': r[0], 'start': int(r[1]), 'end': int(r[2])}
                if len(r) > 3:
                    d['label'] = r[3]
                normalized.append(d)
            else:
                normalized.append(r)

        body = {
            'regions': normalized,
            'spanning': self._spanning_param(spanning) == 'true',   # the call's, the client's, else off (Codex r2 H1)
            'max_reads_per_region': max_reads_per_region,
            'anchor': anchor,
        }
        if dataset_id:
            body['dataset_ids'] = [dataset_id]
        if target_width:
            body['target_width'] = target_width
        if sample_seed:
            body['sample_seed'] = str(sample_seed)
        if include_deam_opportunities:
            body['include_deam_opportunities'] = True
        return self._post('/api/reads/compile', body)

    def render_compiled(self, regions: list, width: int = 2000,
                        row_height: int = 3, max_reads: int = 500,
                        show_mods: bool = False, show_fire: bool = False,
                        sort_by: str = None, title: str = None,
                        dataset_id: str = None, spanning: Optional[bool] = None,
                        anchor: str = 'center', target_width: int = None,
                        max_reads_per_region: int = 200,
                        sample_seed: str = None,
                        include_deam_opportunities: bool = False) -> 'PILImage.Image':
        """Compile reads from multiple regions and render as a single PIL Image.

        Args:
            regions: List of region dicts/tuples (same format as compile_regions)
            sort_by: 'accessibility', 'kmeans', 'region', or None
            show_mods: Show methylation marks
            show_fire: Show FIRE overlay
            include_deam_opportunities: Show possible C/G edge rugs and use
                explicit DAF events for black observed marks
            title: Title text
            sample_seed: Optional seed for reproducible per-region sampling
            Other args: forwarded to compile endpoint

        Returns:
            PIL Image

        Example::

            img = b.render_compiled(
                [('chr1', 1000, 5000, 'TSS1'), ('chr2', 50000, 54000, 'TSS2')],
                show_mods=True, sort_by='kmeans', row_height=4,
            )
            img.save('compiled.png')
        """
        from PIL import Image as PILImageMod
        import io as _io

        normalized = []
        for r in regions:
            if isinstance(r, (list, tuple)):
                d = {'chrom': r[0], 'start': int(r[1]), 'end': int(r[2])}
                if len(r) > 3:
                    d['label'] = r[3]
                normalized.append(d)
            else:
                normalized.append(r)

        body = {
            'regions': normalized,
            'spanning': self._spanning_param(spanning) == 'true',   # the call's, the client's, else off (Codex r2 H1)
            'max_reads_per_region': max_reads_per_region,
            'anchor': anchor,
        }
        if dataset_id:
            body['dataset_ids'] = [dataset_id]
        if target_width:
            body['target_width'] = target_width
        if sample_seed:
            body['sample_seed'] = str(sample_seed)
        if include_deam_opportunities:
            body['include_deam_opportunities'] = True

        params = {
            'width': width, 'row_height': row_height, 'max_reads': max_reads,
            'show_mods': str(show_mods).lower(), 'show_fire': str(show_fire).lower(),
        }
        if sort_by:
            params['sort_by'] = sort_by
        if title:
            params['title'] = title

        r = self._post_response("/api/render/compile", data=body, params=params, timeout=120)

        if r.headers.get('content-type', '').startswith('application/json'):
            data = r.json()
            raise RuntimeError(data.get('error', 'Render failed'))

        return PILImageMod.open(_io.BytesIO(r.content))

    # =========================================================================
    # Micro-C / DAF-C
    # =========================================================================

    def get_microc_matrix(self, chrom: str = None, start: int = None,
                          end: int = None, normalization: str = 'none',
                          resolution: int = None) -> dict:
        """Get Micro-C contact matrix data.

        Returns dict with 'matrix', 'resolution', and region metadata.
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'normalization': normalization}
        if resolution is not None:
            params['resolution'] = resolution
        return self._get('/api/microc/matrix/data', params=params)

    def get_microc_arcs(self, chrom: str = None, start: int = None,
                        end: int = None, threshold: float = 0.1,
                        max_arcs: int = 100, min_distance: int = 5000,
                        max_distance: int = 500000, resolution: int = None,
                        normalization: str = 'none', min_count: int = 0,
                        merge_bin: int = 0, stable_strength: bool = False,
                        oe_floor: float = 0, acc_correct: bool = False,
                        acc_log: bool = False) -> list:
        """Get top Micro-C contact pairs as arcs."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'threshold': threshold, 'max_arcs': max_arcs,
                  'min_distance': min_distance, 'max_distance': max_distance,
                  'normalization': normalization, 'min_count': min_count,
                  'merge_bin': merge_bin,
                  'stable_strength': str(stable_strength).lower(),
                  'oe_floor': oe_floor,
                  'acc_correct': str(acc_correct).lower(),
                  'acc_log': str(acc_log).lower()}
        if resolution is not None:
            params['resolution'] = resolution
        resp = self._get('/api/microc/arcs', params=params)
        return resp.get('arcs', [])

    def get_microc_virtual4c(self, viewpoint_start: int = None,
                             viewpoint_end: int = None,
                             profile_start: int = None,
                             profile_end: int = None,
                             chrom: str = None, start: int = None,
                             end: int = None, position: int = None,
                             resolution: int = None,
                             normalization: str = 'none') -> dict:
        """Get Micro-C virtual 4C profile from a viewpoint position."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        if position is not None and viewpoint_start is None:
            viewpoint_start = int(position)
            viewpoint_end = int(position) + 1
        if viewpoint_start is None:
            midpoint = (int(start) + int(end)) // 2
            viewpoint_start = midpoint
            viewpoint_end = midpoint + 1
        if viewpoint_end is None:
            viewpoint_end = int(viewpoint_start) + 1
        profile_start = int(start) if profile_start is None else int(profile_start)
        profile_end = int(end) if profile_end is None else int(profile_end)
        params = {
            'chrom': chrom,
            'viewpoint_start': int(viewpoint_start),
            'viewpoint_end': int(viewpoint_end),
            'profile_start': profile_start,
            'profile_end': profile_end,
            'normalization': normalization,
        }
        if resolution is not None:
            params['resolution'] = resolution
        return self._get('/api/microc/virtual4c', params=params)

    # =========================================================================
    # Data Retrieval (extended)
    # =========================================================================

    def get_chroms(self) -> list:
        """Get list of chromosomes with sizes."""
        return self._get('/api/chroms').get('chroms', [])

    def get_chromosomes(self) -> dict:
        """Frontend-name wrapper returning the full `/api/chroms` response."""
        return self._get('/api/chroms')

    def get_genes(self, chrom: str = None, start: int = None,
                  end: int = None) -> list:
        """Get gene annotations in a region."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        return self._get('/api/genes', params={
            'chrom': chrom, 'start': int(start), 'end': int(end)
        }).get('genes', [])

    def _compact_all_params(self, chrom: str = None, start: int = None,
                            end: int = None, dataset_id: str = None,
                            spanning: Optional[bool] = None,
                            include_methylation: bool = False,
                            include_layers: bool = False,
                            layer_names: Optional[Union[str, Sequence[str]]] = None,
                            min_fp_quality: Optional[int] = None,
                            min_footprints: Optional[int] = None,
                            fill_gap_size: int = None,
                            max_reads: Optional[int] = None,
                            profile_max_reads: Optional[int] = None,
                            infer_legacy_layers: Optional[bool] = None,
                            legacy_nuc_min_size: Optional[int] = None,
                            sample_seed: str = None,
                            include_duplicates: Optional[bool] = None,
                            include_qcfail: Optional[bool] = None,
                            hide_uncalled: Optional[bool] = None,
                            strand: Optional[str] = None) -> Tuple[dict, Optional[str]]:
        """Build `/api/reads/compact_all` params plus the resolved dataset ID."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        target_id = self.resolve_dataset_id(dataset_id)
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning),
                  'include_methylation': str(include_methylation).lower(),
                  'max_reads': 0 if max_reads is None else int(max_reads)}
        if target_id:
            params['dataset_id'] = target_id
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        layer_names_param = self._layer_names_param(layer_names)
        if layer_names_param:
            params['include_layers'] = 'true'
            params['layer_names'] = layer_names_param
        elif include_layers:
            params['include_layers'] = 'true'
        if min_fp_quality is not None:
            # An explicit value (0 too) wins over the client's read policy.
            params['min_fp_quality'] = int(min_fp_quality)
        if min_footprints is not None:
            params['min_footprints'] = int(min_footprints)
        self._add_read_policy_params(params, include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                                     hide_uncalled=hide_uncalled, min_footprints=min_footprints)
        if fill_gap_size is not None:
            params['fill_gap_size'] = fill_gap_size
        if profile_max_reads is not None:
            params['profile_max_reads'] = int(profile_max_reads)
        if infer_legacy_layers is not None:
            params['infer_legacy_layers'] = str(bool(infer_legacy_layers)).lower()
        if legacy_nuc_min_size is not None:
            params['legacy_nuc_min_size'] = int(legacy_nuc_min_size)
        if strand:
            # A DAF panel's strand ('CT' / 'GA'): that strand's reads only, as the panel's read track.
            params['strand'] = str(strand).upper()
        return params, target_id

    def get_all_reads_response(self, chrom: str = None, start: int = None,
                               end: int = None, dataset_id: str = None,
                               spanning: Optional[bool] = None,
                               include_methylation: bool = False,
                               include_layers: bool = False,
                               layer_names: Optional[Union[str, Sequence[str]]] = None,
                               min_fp_quality: Optional[int] = None,
                               min_footprints: Optional[int] = None,
                               fill_gap_size: int = None,
                               max_reads: Optional[int] = None,
                               profile_max_reads: Optional[int] = None,
                               infer_legacy_layers: Optional[bool] = None,
                               legacy_nuc_min_size: Optional[int] = None,
                               sample_seed: str = None,
                               include_duplicates: Optional[bool] = None,
                               include_qcfail: Optional[bool] = None,
                               hide_uncalled: Optional[bool] = None,
                               strand: Optional[str] = None) -> dict:
        """Get the raw compact-all response, including per-dataset count metadata.

        The response shape mirrors the browser API:
        ``{"datasets": {dataset_id: {"reads": [...], "display_count": ...}}}``.
        Count fields include ``display_count``, ``working_count``,
        ``total_in_scope``, ``total_spanning``, and metaprofile pool metadata
        when served by a current backend.
        """
        params, _target_id = self._compact_all_params(
            chrom=chrom,
            start=start,
            end=end,
            dataset_id=dataset_id,
            spanning=spanning,
            include_methylation=include_methylation,
            include_layers=include_layers,
            layer_names=layer_names,
            min_fp_quality=min_fp_quality,
            min_footprints=min_footprints,
            fill_gap_size=fill_gap_size,
            max_reads=max_reads,
            profile_max_reads=profile_max_reads,
            infer_legacy_layers=infer_legacy_layers,
            legacy_nuc_min_size=legacy_nuc_min_size,
            sample_seed=sample_seed,
            include_duplicates=include_duplicates,
            include_qcfail=include_qcfail,
            hide_uncalled=hide_uncalled, strand=strand,
        )
        return self._get('/api/reads/compact_all', params=params)

    def get_all_reads(self, chrom: str = None, start: int = None,
                      end: int = None, dataset_id: str = None,
                      spanning: Optional[bool] = None,
                      include_methylation: bool = False,
                      include_layers: bool = False,
                      layer_names: Optional[Union[str, Sequence[str]]] = None,
                      min_fp_quality: Optional[int] = None,
                      min_footprints: Optional[int] = None,
                      fill_gap_size: int = None,
                      max_reads: Optional[int] = None,
                      profile_max_reads: Optional[int] = None,
                      infer_legacy_layers: Optional[bool] = None,
                      legacy_nuc_min_size: Optional[int] = None,
                      sample_seed: str = None,
                      include_duplicates: Optional[bool] = None,
                      include_qcfail: Optional[bool] = None,
                      hide_uncalled: Optional[bool] = None,
                      strand: Optional[str] = None) -> list:
        """Get all compact reads for one dataset.

        By default this disables the `/api/reads/compact_all` display cap
        (`max_reads=0`). Pass a positive max_reads to request a capped response.
        ``profile_max_reads`` controls only endpoint-computed metaprofiles.
        Use :meth:`get_all_reads_response` when you also need display/working/
        in-scope count metadata. Use with caution on large regions.
        """
        params, target_id = self._compact_all_params(
            chrom=chrom,
            start=start,
            end=end,
            dataset_id=dataset_id,
            spanning=spanning,
            include_methylation=include_methylation,
            include_layers=include_layers,
            layer_names=layer_names,
            min_fp_quality=min_fp_quality,
            min_footprints=min_footprints,
            fill_gap_size=fill_gap_size,
            max_reads=max_reads,
            profile_max_reads=profile_max_reads,
            infer_legacy_layers=infer_legacy_layers,
            legacy_nuc_min_size=legacy_nuc_min_size,
            sample_seed=sample_seed,
            include_duplicates=include_duplicates,
            include_qcfail=include_qcfail,
            hide_uncalled=hide_uncalled, strand=strand,
        )
        response = self._get('/api/reads/compact_all', params=params)
        datasets = response.get('datasets', {})
        if target_id in datasets:
            return datasets[target_id].get('reads', [])
        if (not dataset_id or str(dataset_id).strip() == LEGACY_PRIMARY_DATASET_ID) and datasets:
            first_dataset = next(iter(datasets.values()))
            return first_dataset.get('reads', [])
        return []

    def get_reads_image(self, chrom: str = None, start: int = None,
                        end: int = None, dataset_id: str = None,
                        width: int = 2000, height: int = None,
                        spanning: Optional[bool] = None) -> 'PILImage.Image':
        """Get reads rendered as a PNG image (server-side)."""
        from PIL import Image as PILImageMod
        import io as _io
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'width': width, 'spanning': self._spanning_param(spanning)}
        if dataset_id:
            params['dataset_id'] = dataset_id
        if height:
            params['height'] = height
        r = self._get_response("/api/reads/image", params=params, timeout=60)
        return PILImageMod.open(_io.BytesIO(r.content))

    def get_meta_all(self, chrom: str = None, start: int = None,
                     end: int = None, dataset_ids: List[str] = None,
                     spanning: Optional[bool] = None) -> dict:
        """Get metaprofiles for all datasets at once."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'spanning': self._spanning_param(spanning)}
        if dataset_ids:
            params['dataset_ids'] = ','.join(dataset_ids)
        return self._get('/api/meta_all', params=params)

    # =========================================================================
    # Tracks (extended)
    # =========================================================================

    def get_track_signal(self, track_idx: int, chrom: str = None,
                         start: int = None, end: int = None,
                         bins: int = 500) -> list:
        """Get signal values from an orthogonal track (BigWig, BED, etc.)."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'bins': bins}
        resp = self._get(f'/api/tracks/{track_idx}', params=params)
        return resp.get('values', [])

    def get_track_data(self, track_idx: int, chrom: str = None,
                       start: int = None, end: int = None,
                       bins: int = None) -> dict:
        """Frontend-name wrapper returning the full track data response."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end)}
        if bins is not None:
            params['bins'] = int(bins)
        return self._get(f'/api/tracks/{track_idx}', params=params)

    def get_track_annotations(self, track_idx: int, chrom: str = None,
                              start: int = None, end: int = None,
                              filter_names: Optional[Union[str, Sequence[str]]] = None) -> list:
        """Get annotation intervals from a track (BigBed, BED, motif)."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end)}
        names = self._comma_param(filter_names)
        if names:
            params['filter_names'] = names
        resp = self._get(f'/api/tracks/{track_idx}/annotations', params=params)
        return resp.get('intervals', resp.get('annotations', []))

    def get_bigbed_names(self, url: str, genome: str = None,
                         sample_size: int = None) -> dict:
        """Get unique names from a BigBed-backed motif/annotation source."""
        params = {'url': url}
        if genome:
            params['genome'] = genome
        if sample_size is not None:
            params['sample_size'] = int(sample_size)
        return self._get('/api/bigbed/names', params=params)

    def get_big_bed_names(self, url: str, genome: str = None,
                          sample_size: int = None) -> dict:
        """Acronym-preserving alias for `get_bigbed_names`."""
        return self.get_bigbed_names(url=url, genome=genome, sample_size=sample_size)

    def add_motif_track(self, name: str, sequence: str, threshold: float = 0.8,
                        render_mode: str = None) -> dict:
        """Add a motif track by DNA sequence (scans reference for matches)."""
        body = {'label': name, 'sequence': sequence, 'threshold': threshold}
        if render_mode:
            body['render_mode'] = render_mode
        return self._post('/api/tracks/add_motif_sequence', body)

    def add_motif_sequence_track(self, sequence: str, label: str = None,
                                 threshold: float = 0.85) -> dict:
        """Alias matching the frontend `addMotifSequenceTrack` helper."""
        body = {'sequence': sequence, 'label': label, 'threshold': threshold}
        return self._post('/api/tracks/add_motif_sequence', body)

    def add_motif_pwm_track(self, name: str, counts: dict, label: str = None,
                            threshold: float = 0.85) -> dict:
        """Add a motif track from a raw A/C/G/T PWM or count dictionary."""
        body = {'name': name, 'counts': counts, 'label': label, 'threshold': threshold}
        return self._post('/api/tracks/add_motif_pwm', body)

    def add_motif_track_file(self, file_path: str, format: str = None,
                             threshold: float = 0.8) -> dict:
        """Add motif tracks from a file (JASPAR, MEME, PFM, HOMER)."""
        body = {'file_path': file_path, 'threshold': threshold}
        if format:
            body['format'] = format
        return self._post('/api/tracks/add_motif_file', body)

    def search_jaspar(self, query: str, limit: int = 20, genome: str = None) -> List[dict]:
        """Search JASPAR CORE by TF name or matrix ID (e.g. ``"CTCF"``, ``"MA0139"``)."""
        params = {'q': query, 'limit': int(limit)}
        if genome:
            params['genome'] = genome
        result = self._get('/api/motifs/jaspar/search', params)
        if not result.get('available', True):
            raise RuntimeError(result.get('message') or 'JASPAR search unavailable (pip install pyjaspar)')
        return result.get('results', [])

    def add_jaspar_motifs(self, names_or_ids: Union[str, Sequence[str]],
                          threshold: float = 0.85) -> dict:
        """Add JASPAR motifs as scanned tracks, by matrix ID or TF name.

        Names resolve to the best exact match for the loaded genome, the same
        way the browser's motif box does.
        """
        wanted = [names_or_ids] if isinstance(names_or_ids, str) else list(names_or_ids)
        ids, unknown = [], []
        for item in wanted:
            item_upper = str(item).strip().upper()
            hits = self.search_jaspar(item)
            match = next((h for h in hits if h['matrix_id'].upper() == item_upper
                          or h['matrix_id'].split('.')[0].upper() == item_upper
                          or h['name'].upper() == item_upper), None)
            if match:
                ids.append(match['matrix_id'])
            else:
                unknown.append(item)
        if not ids:
            raise ValueError(f"No JASPAR motif named {', '.join(map(str, unknown))}")
        result = self._post('/api/tracks/add_motif_jaspar', {'matrix_ids': ids, 'threshold': threshold})
        if unknown:
            result['not_found'] = unknown
        return result

    def add_motif_file_tracks(self, file_path: str, format: str = None,
                              threshold: float = 0.8) -> dict:
        """Alias matching the frontend `addMotifFileTracks` helper."""
        return self.add_motif_track_file(file_path=file_path, format=format, threshold=threshold)

    def filter_track(self, track_idx: int,
                     filter_names: Optional[Union[str, Sequence[str]]] = None) -> dict:
        """Filter track annotations by one or more names; pass None/empty to clear."""
        names = self._comma_param(filter_names)
        body = {'filter_names': names.split(',') if names else None}
        return self._post(f'/api/tracks/{track_idx}/filter', body)

    def update_track_filter(self, track_idx: int,
                            filter_names: Optional[Union[str, Sequence[str]]] = None) -> dict:
        """Alias matching the frontend `updateTrackFilter` helper."""
        return self.filter_track(track_idx, filter_names=filter_names)

    def reorder_tracks(self, from_index: int, to_index: int) -> dict:
        """Move one orthogonal track from ``from_index`` to ``to_index``."""
        return self._post('/api/tracks/reorder', {
            'from_index': int(from_index),
            'to_index': int(to_index),
        })

    # =========================================================================
    # Clustering (extended)
    # =========================================================================

    def assign_to_clusters(self, cluster_patterns: dict, peak_regions: list,
                           dataset_ids: List[str] = None,
                           chrom: str = None, start: int = None, end: int = None,
                           spanning: Optional[bool] = None, sample_seed: str = None,
                           cluster_feature_rules: Sequence[dict] = None,
                           **kwargs) -> dict:
        """Assign reads to existing cluster patterns (for dynamic clustering).

        Args:
            cluster_patterns: {cluster_id: [binary_pattern]} from previous clustering
            peak_regions: Peak region dicts with 'start', 'end', 'mode'
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = f"chrom={chrom}&start={int(start)}&end={int(end)}&spanning={self._spanning_param(spanning)}"
        body = {'cluster_patterns': cluster_patterns, 'peak_regions': peak_regions}
        if dataset_ids:
            body['dataset_ids'] = dataset_ids
        if sample_seed:
            body['sample_seed'] = str(sample_seed)
        rules = self._cluster_feature_rules_for_regions(peak_regions, cluster_feature_rules)
        if rules:
            body['cluster_feature_rules'] = rules
        body.update(kwargs)
        return self._post(f"/api/assign_to_clusters?{params}", body)

    def refill_cluster_assignments(self, fit: dict, dataset_id: str, chrom: str = None, start: int = None,
                                   end: int = None, spanning: Optional[bool] = None, max_distance: float = 0.5,
                                   overlap_mode: str = 'aggressive', min_footprints: int = None,
                                   max_terminal_gap: int = None, min_fp_quality: int = None,
                                   sample_seed: str = None, cluster_feature_rules: Sequence[dict] = None,
                                   read_ids: Optional[Sequence[str]] = None,
                                   exclude_read_ids: Optional[Sequence[str]] = None,
                                   subnucleosomal_threshold: Optional[int] = None,
                                   accessibility_threshold: Optional[float] = None) -> dict:
        """The browser's cluster refill for a notebook: every read in view (after the read filters) assigned to a
        fit, the fitted reads keeping their labels.

        Args:
            fit: a ``cluster_all`` / ``cluster_all_reads`` response (its ``peak_regions`` and ``cluster_centroids``
                + ``cluster_peak_widths``, or ``cluster_patterns``, and ``results[dataset_id]['assignments']``).
            max_distance: reads farther than this from every cluster (mean squared difference over the read's
                observed features, 0-1; for patterns the share of differing peaks) stay Unassigned (-1). 1: none.
            min_footprints, max_terminal_gap, min_fp_quality: the read track's filters (Min footprints; Max gap,
                0 = "Hide terminal gaps" off; Min footprint quality), applied before assignment. None: the server's
                request defaults (5, 500 bp, 0), as for every client request.
            read_ids: the reads the panel shows (a read filter); None: the notebook's read filter for the dataset
                (:meth:`get_read_filter`), else every read. exclude_read_ids: reads hidden in the panel.
            subnucleosomal_threshold, accessibility_threshold: the fit's feature thresholds (None: the fit's, else
                the browser defaults 90 / 0.5). The fit's metric cohort (``cluster_metric_cohort``) is sent with it.

        Returns ``{'assignments', 'added', 'counts', 'working_count'}``: final labels for the whole working set,
        the reads the fit didn't label, each cluster's reads in the working set, and that set's size.
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        if not 0 <= float(max_distance) <= 1:
            raise ValueError("max_distance must be between 0 and 1")
        centroids = fit.get('cluster_centroids') or {}
        patterns = fit.get('cluster_patterns') or {}
        if not centroids and not patterns:
            raise ValueError("fit has neither cluster_centroids nor cluster_patterns: nothing to assign to")
        extra = {'max_distance': float(max_distance), 'overlap_mode': overlap_mode}
        if not patterns:
            extra.update(cluster_centroids=centroids, cluster_peak_widths=fit.get('cluster_peak_widths') or [])
        params = f"chrom={chrom}&start={int(start)}&end={int(end)}&spanning={self._spanning_param(spanning)}"
        for name, value in (('min_footprints', min_footprints), ('max_terminal_gap', max_terminal_gap),
                            ('min_fp_quality', min_fp_quality)):
            if value is not None:
                params += f"&{name}={int(value)}"
        # A result for the notebook, never published: the workspace's stored fit may be another one by now.
        body = {'cluster_patterns': patterns, 'peak_regions': fit.get('peak_regions') or [],
                'dataset_ids': [dataset_id], 'publish': False, **extra}
        if sample_seed:
            body['sample_seed'] = str(sample_seed)
        rules = self._cluster_feature_rules_for_regions(body['peak_regions'], cluster_feature_rules)
        if rules:
            body['cluster_feature_rules'] = rules
        if read_ids is None:
            read_ids = self.get_read_filter(dataset_id) or None
        if read_ids is not None or exclude_read_ids:
            body['viewports'] = [{'dataset_id': dataset_id, 'result_key': dataset_id, 'chrom': chrom,
                                  'start': int(start), 'end': int(end),
                                  **({'read_ids': [str(r) for r in read_ids]} if read_ids is not None else {}),
                                  **({'exclude_read_ids': [str(r) for r in exclude_read_ids]} if exclude_read_ids else {})}]
        for name, value in (('subnucleosomal_threshold', subnucleosomal_threshold),
                            ('accessibility_threshold', accessibility_threshold)):
            value = value if value is not None else fit.get(name)
            if value is not None:
                body[name] = value
        if fit.get('cluster_metric_cohort'):
            body['cluster_metric_cohort'] = fit['cluster_metric_cohort']
        res = self._post(f"/api/assign_to_clusters?{params}", body)
        result = (res.get('results') or {}).get(dataset_id) or {}
        fitted = ((fit.get('results') or {}).get(dataset_id) or {}).get('assignments') or {}
        returned = result.get('assignments') or {}
        final = {rid: fitted.get(rid, c) for rid, c in returned.items()}
        counts: Dict[int, int] = {}
        for c in final.values():
            counts[int(c)] = counts.get(int(c), 0) + 1
        return {'assignments': final, 'added': {r: c for r, c in returned.items() if r not in fitted},
                'counts': counts, 'working_count': int(result.get('working_count', len(returned)))}

    def get_dataset_panels(self) -> List[Dict[str, Any]]:
        """Return open dataset panels with their dataset IDs, state keys, loci, link groups,
        minimized state, and cluster pop-out provenance.

        When a live browser tab is connected, returns its synced panel layout enriched with
        server dataset metadata. In headless mode, synthesizes one panel entry per loaded dataset.
        """
        datasets = self.get_datasets()
        by_id = {str(d.get("id")): d for d in datasets if isinstance(d, dict) and d.get("id")}
        raw_dataset_panels = None
        raw_panels = None
        settings: Dict[str, Any] = {}
        try:
            synced = self.get_browser_settings()
            if isinstance(synced, dict):
                settings = synced.get("settings") if isinstance(synced.get("settings"), dict) else synced
                if isinstance(settings.get("dataset_panels"), list) and settings["dataset_panels"]:
                    raw_dataset_panels = settings["dataset_panels"]
                elif isinstance(settings.get("panels"), list) and settings["panels"]:
                    raw_panels = settings["panels"]
        except Exception:
            raw_dataset_panels = None
            raw_panels = None

        out: List[Dict[str, Any]] = []
        if raw_dataset_panels:
            for p in raw_dataset_panels:
                if not isinstance(p, dict) or not p.get("dataset_id"):
                    continue
                did = str(p["dataset_id"])
                ds = by_id.get(did, {})
                pool = ds.get("read_pool")
                out.append({
                    "panel_id": str(p.get("panel_id") or did),
                    "dataset_id": did,
                    "state_key": str(p.get("state_key") or did),
                    "label": ds.get("label") or did,
                    "color": ds.get("color"),
                    "collapsed": bool(p.get("collapsed", False)),
                    "link_group": p.get("link_group"),
                    "label_space": p.get("label_space"),
                    "pop_out_of": p.get("pop_out_of") or (pool.get("source_dataset_id") if isinstance(pool, dict) else None),
                    "locus": p.get("locus"),
                    "strand": p.get("strand"),
                    "read_ids": list(p["read_ids"]) if isinstance(p.get("read_ids"), list) else None,
                    "exclude_read_ids": list(p["exclude_read_ids"]) if isinstance(p.get("exclude_read_ids"), list) else None,
                    "read_pool": pool,
                })
            if out:
                return out

        if raw_panels:
            label_spaces = settings.get("clusterLabelSpace") if isinstance(settings.get("clusterLabelSpace"), dict) else {}
            for p in raw_panels:
                if not isinstance(p, dict) or p.get("contentType") != "dataset" or not p.get("datasetId"):
                    continue
                did = str(p["datasetId"])
                skey = str(p.get("stateKey") or did)
                ds = by_id.get(did, {})
                pool = ds.get("read_pool")
                out.append({
                    "panel_id": str(p.get("id") or did),
                    "dataset_id": did,
                    "state_key": skey,
                    "label": ds.get("label") or did,
                    "color": ds.get("color"),
                    "collapsed": bool(p.get("collapsed", False)),
                    "link_group": p.get("linkGroup"),
                    "label_space": label_spaces.get(skey),
                    "pop_out_of": p.get("popOutOf") or (pool.get("source_dataset_id") if isinstance(pool, dict) else None),
                    "locus": p.get("viewportOverride"),
                    "strand": p.get("strand"),
                    "read_ids": None,
                    "exclude_read_ids": None,
                    "read_pool": pool,
                })
            if out:
                return out

        for ds in datasets:
            if not isinstance(ds, dict) or not ds.get("id"):
                continue
            did = str(ds["id"])
            pool = ds.get("read_pool")
            out.append({
                "panel_id": did,
                "dataset_id": did,
                "state_key": did,
                "label": ds.get("label") or did,
                "color": ds.get("color"),
                "collapsed": False,
                "link_group": None,
                "pop_out_of": pool.get("source_dataset_id") if isinstance(pool, dict) else None,
                "locus": pool.get("origin") if isinstance(pool, dict) else None,
                "read_pool": pool,
            })
        return out

    def pop_out_clusters(
        self,
        cluster_ids: Optional[Sequence[int]] = None,
        *,
        source_dataset: Optional[str] = None,
        source_panel: Optional[str] = None,
        sources: Optional[Sequence[Dict[str, Any]]] = None,
        combine: str = "union",
        mode: str = "follow",
        membership: str = "current",
        minimize_source: bool = True,
        fit: Optional[Dict[str, Any]] = None,
        chrom: Optional[str] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        read_ids: Optional[Sequence[str]] = None,
        exclude_read_ids: Optional[Sequence[str]] = None,
        labels: Optional[Sequence[str]] = None,
        colors: Optional[Sequence[str]] = None,
        include_unassigned: bool = False,
        max_created: int = 8,
        max_members: int = 500_000,
        min_footprints: Optional[int] = None,
        max_terminal_gap: Optional[int] = None,
        min_fp_quality: Optional[int] = None,
        spanning: Optional[bool] = None,
        include_duplicates: Optional[bool] = None,
        include_qcfail: Optional[bool] = None,
        hide_uncalled: Optional[bool] = None,
        sync_ui: bool = True,
    ) -> List[Dict[str, Any]]:
        """Pop one or more clusters out as first-class read-restricted native BAM datasets.

        Each created dataset owns a private indexed BAM holding exactly its eligible molecules,
        with identical membership (verified by SHA-256 ``membership_digest``) to the browser UI.

        Args:
            cluster_ids: Cluster integer IDs to pop out (ignored when ``sources`` is passed).
            source_dataset: Source dataset ID (default: first loaded dataset).
            source_panel: Source panel ID; when linked with other panels in one label space,
                pops the selected clusters out of each linked dataset separately (never pooled).
            sources: Explicit list of per-source spec dicts for multi-panel batch creation.
            combine: ``"union"`` (combine selected clusters per source panel) or ``"separate"``
                (one dataset per cluster per source panel).
            mode: ``"follow"`` (default: keep starting reads and take in refilled reads on
                pan/zoom-out) or ``"freeze"`` (alias ``"snapshot"``: exact starting molecules).
            membership: ``"current"`` (default: include refilled reads) or ``"fit"`` (fit-only).
            minimize_source: Minimize source panel(s) in a live browser tab (default True).
            fit: Optional ``cluster_all`` response dict for headless workflows.
            chrom, start, end: Origin genomic window (defaults to current browser/fit region).
            read_ids, exclude_read_ids: Optional panel-level read inclusion/exclusion scope.
            labels, colors: Optional explicit labels/colors for the created datasets.
            include_unassigned: Whether unassigned reads (-1) may be included explicitly.
            max_created: Maximum datasets per batch (default 8).
            max_members: Maximum reads per dataset (default 500,000).
            sync_ui: Queue a UI panel-sync action for any live browser tab (default True).

        Returns:
            List of pool descriptors with ``dataset_id``, ``label``, ``color``, ``count``,
            ``fit_count``, ``refill_count``, ``membership_digest``, ``read_pool``, and ``dataset``.
        """
        origin_default = None
        if chrom is not None and start is not None and end is not None:
            origin_default = {"chrom": str(chrom), "start": int(start), "end": int(end)}
        else:
            try:
                reg = self.get_region()
                if reg and reg.get("chrom") and reg.get("end") is not None and int(reg["end"]) > int(reg.get("start", 0)):
                    origin_default = {
                        "chrom": str(reg["chrom"]),
                        "start": int(reg.get("start", 0)),
                        "end": int(reg["end"]),
                    }
            except Exception:
                origin_default = None

        def _fit_model_from(fit_dict: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            if not isinstance(fit_dict, dict):
                return None
            model: Dict[str, Any] = {}
            if fit_dict.get("cluster_patterns"):
                model["patterns"] = fit_dict["cluster_patterns"]
            if fit_dict.get("cluster_centroids"):
                model["centroids"] = fit_dict["cluster_centroids"]
            if fit_dict.get("cluster_peak_widths") is not None:
                model["peak_widths"] = fit_dict["cluster_peak_widths"]
            if fit_dict.get("peak_regions"):
                model["peak_regions"] = fit_dict["peak_regions"]
            if fit_dict.get("subnucleosomal_threshold") is not None:
                model["subnucleosomal_threshold"] = fit_dict["subnucleosomal_threshold"]
            if fit_dict.get("accessibility_threshold") is not None:
                model["accessibility_threshold"] = fit_dict["accessibility_threshold"]
            if fit_dict.get("cluster_metric_cohort"):
                model["metric_cohort"] = fit_dict["cluster_metric_cohort"]
            return model or None

        spec_list: List[Dict[str, Any]] = []
        if sources is not None:
            for item in sources:
                entry = dict(item)
                if "source_dataset" in entry and "source_dataset_id" not in entry:
                    entry["source_dataset_id"] = entry.pop("source_dataset")
                if "origin" not in entry and origin_default is not None:
                    entry["origin"] = dict(origin_default)
                entry.setdefault("combine", combine)
                entry.setdefault("mode", mode)
                entry.setdefault("membership", membership)
                entry.setdefault("include_unassigned", include_unassigned)
                spec_list.append(entry)
        else:
            if not cluster_ids:
                raise ValueError("cluster_ids must contain at least one cluster id")
            cids = [int(c) for c in cluster_ids]
            resolved_sources: List[Dict[str, Any]] = []
            if source_panel is not None:
                panels = self.get_dataset_panels()
                hit = next((p for p in panels if p["panel_id"] == source_panel), None)
                if hit is None:
                    # Never silently fall back to the first dataset when an explicit panel ID was requested (H6).
                    raise ValueError(f"Dataset panel not found: {source_panel!r}")
                if hit.get("link_group"):
                    hit_space = hit.get("label_space")
                    linked = [
                        p for p in panels
                        if p.get("link_group") == hit["link_group"]
                        and (hit_space is None or p.get("label_space") in (None, hit_space))
                    ]
                    seen_ds = set()
                    for lp in linked:
                        if lp["dataset_id"] not in seen_ds:
                            seen_ds.add(lp["dataset_id"])
                            resolved_sources.append(lp)
                else:
                    resolved_sources.append(hit)
            else:
                did = self.resolve_dataset_id(source_dataset)
                if not did:
                    raise ValueError("No loaded dataset available to pop clusters out of")
                resolved_sources.append({"dataset_id": did, "panel_id": None, "locus": None})

            fit_model = _fit_model_from(fit)
            for src_panel in resolved_sources:
                ds_id = src_panel["dataset_id"]
                panel_id = src_panel.get("panel_id")
                panel_locus = src_panel.get("locus")
                entry: Dict[str, Any] = {
                    "source_dataset_id": ds_id,
                    "cluster_ids": cids,
                    "combine": combine,
                    "mode": mode,
                    "membership": membership,
                    "include_unassigned": include_unassigned,
                }
                if panel_id:
                    entry["source_panel_id"] = panel_id
                if src_panel.get("strand"):
                    entry["strand"] = src_panel["strand"]
                if src_panel.get("label_space"):
                    entry["label_space"] = src_panel["label_space"]
                eff_origin = panel_locus or origin_default
                if eff_origin is not None:
                    entry["origin"] = dict(eff_origin)
                # Merge panel-level read filter and excluded reads with any explicit caller scope (H6).
                eff_read_ids = list(read_ids) if read_ids is not None else None
                panel_rf = src_panel.get("read_ids")
                if panel_rf:
                    if eff_read_ids is None:
                        eff_read_ids = list(panel_rf)
                    else:
                        pf_set = set(panel_rf)
                        eff_read_ids = [r for r in eff_read_ids if r in pf_set]
                if eff_read_ids is not None:
                    entry["read_ids"] = [str(r) for r in eff_read_ids]
                merged_excl = set(str(r) for r in (exclude_read_ids or []))
                if src_panel.get("exclude_read_ids"):
                    merged_excl.update(str(r) for r in src_panel["exclude_read_ids"])
                if merged_excl:
                    entry["exclude_read_ids"] = sorted(merged_excl)
                if labels is not None:
                    entry["labels"] = list(labels)
                if colors is not None:
                    entry["colors"] = list(colors)
                if isinstance(fit, dict):
                    fit_res = (fit.get("results") or {}).get(ds_id) or {}
                    if isinstance(fit_res.get("assignments"), dict):
                        entry["assignments"] = {str(k): int(v) for k, v in fit_res["assignments"].items()}
                        entry["fit_assignments"] = dict(entry["assignments"])
                if fit_model is not None:
                    entry["fit_model"] = fit_model
                spec_list.append(entry)

        query_params: Dict[str, Any] = {}
        for k, v in (
            ("min_footprints", min_footprints),
            ("max_terminal_gap", max_terminal_gap),
            ("min_fp_quality", min_fp_quality),
        ):
            if v is not None:
                query_params[k] = int(v)
        for k, v in (
            ("spanning", spanning),
            ("include_duplicates", include_duplicates),
            ("include_qcfail", include_qcfail),
            ("hide_uncalled", hide_uncalled),
        ):
            if v is not None:
                query_params[k] = "true" if v else "false"

        res = self._post(
            "/api/datasets/pop_out_clusters",
            {
                "sources": spec_list,
                "max_created": int(max_created),
                "max_members": int(max_members),
            },
            params=query_params or None,
        )
        datasets_by_id = {
            str(d.get("id")): d for d in (res.get("datasets") or []) if isinstance(d, dict) and d.get("id")
        }
        pools = []
        for p in res.get("pools") or []:
            did = str(p["dataset_id"])
            pools.append({**p, "dataset": datasets_by_id.get(did)})

        if sync_ui and pools:
            try:
                self.queue_browser_actions(
                    [
                        {
                            "type": "sync_popout_panels",
                            "datasets": res.get("datasets") or [],
                            "minimize_source": bool(minimize_source),
                        }
                    ],
                    label="Pop out clusters",
                )
            except Exception:
                pass
        return pools

    def get_read_pool(self, dataset_id: str, *, include_members: bool = False) -> Dict[str, Any]:
        """Return metadata, provenance, counts, and optional canonical members for a pop-out dataset."""
        params = {"include_members": "true"} if include_members else {}
        return self._get(f"/api/datasets/{dataset_id}/read_pool", params=params)

    def freeze_read_pool(self, dataset_id: str) -> Dict[str, Any]:
        """Freeze a Follow-mode cluster pop-out dataset to its current molecules."""
        return self._post(f"/api/datasets/{dataset_id}/read_pool/freeze", {})

    def refresh_read_pool(
        self,
        dataset_id: str,
        *,
        chrom: Optional[str] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        read_ids: Optional[Sequence[str]] = None,
        exclude_read_ids: Optional[Sequence[str]] = None,
        reconnect: bool = False,
        min_footprints: Optional[int] = None,
        max_terminal_gap: Optional[int] = None,
        min_fp_quality: Optional[int] = None,
        spanning: Optional[bool] = None,
        include_duplicates: Optional[bool] = None,
        include_qcfail: Optional[bool] = None,
        hide_uncalled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Explicitly refresh a Follow-mode cluster pop-out dataset in a new/widened view."""
        body: Dict[str, Any] = {"reconnect": bool(reconnect)}
        if chrom is not None and start is not None and end is not None:
            body.update(chrom=str(chrom), start=int(start), end=int(end))
        if read_ids is not None:
            body["read_ids"] = [str(r) for r in read_ids]
        if exclude_read_ids is not None:
            body["exclude_read_ids"] = [str(r) for r in exclude_read_ids]
        query_params: Dict[str, Any] = {}
        for k, v in (
            ("min_footprints", min_footprints),
            ("max_terminal_gap", max_terminal_gap),
            ("min_fp_quality", min_fp_quality),
        ):
            if v is not None:
                query_params[k] = int(v)
        for k, v in (
            ("spanning", spanning),
            ("include_duplicates", include_duplicates),
            ("include_qcfail", include_qcfail),
            ("hide_uncalled", hide_uncalled),
        ):
            if v is not None:
                query_params[k] = "true" if v else "false"
        return self._post(
            f"/api/datasets/{dataset_id}/read_pool/refresh",
            body,
            params=query_params or None,
        )

    def popout_tree(self, *, include_members: bool = False) -> Dict[str, Any]:
        """Return the pop-out lineage tree (sources, pop-outs, nested pop-outs, twins, folders, cache sizes).

        Args:
            include_members: If True, include authoritative canonical read-ID lists on each pop-out node.

        Returns:
            Dict with ``nodes``, ``node_order``, ``folders``, ``window_names``, ``total_cache_bytes``,
            ``can_undo``, and ``can_redo``.
        """
        params = {"include_members": "true"} if include_members else {}
        return self._get("/api/popout_tree", params=params)

    def save_tree(
        self,
        path: Optional[Union[str, Path]] = None,
        *,
        branch_node_id: Optional[str] = None,
        include_twins: bool = True,
    ) -> Dict[str, Any]:
        """Export the pop-out lineage tree (whole tree or one branch) as portable JSON.

        Saves authoritative read-ID lists and clustering provenance only (no BAMs, no scratch paths).

        Args:
            path: Optional local file path to write the tree JSON to.
            branch_node_id: If given, export only that node's branch (descendants + ancestor root).
            include_twins: Include linked twins belonging to the exported branch (default True).

        Returns:
            Portable pop-out tree dict (schema ``fiberbrowser.popout_tree/1``).
        """
        import os

        body: Dict[str, Any] = {"include_twins": bool(include_twins)}
        if branch_node_id is not None:
            body["branch_node_id"] = str(branch_node_id)
        exported = self._post("/api/popout_tree/export", body)
        if path is not None:
            out_path = os.path.abspath(os.path.expanduser(os.fspath(path)))
            parent = os.path.dirname(out_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{out_path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(exported, fh, indent=2)
            os.replace(tmp_path, out_path)
        return exported

    def load_tree(
        self,
        source: Union[str, Path, Dict[str, Any]],
        *,
        path_mapping: Optional[Dict[str, str]] = None,
        merge: bool = True,
        check_only: bool = False,
        open_active: bool = False,
        open_nodes: Optional[Sequence[str]] = None,
        sync_ui: bool = True,
    ) -> Dict[str, Any]:
        """Load a saved pop-out tree file or dict, checking source BAMs for missing saved read IDs.

        Membership is restored strictly from the saved read-ID lists (never re-clustering); private
        BAM caches are built lazily on demand when a node is opened.

        Args:
            source: Path to a saved tree JSON file or an already-parsed tree dict.
            path_mapping: Optional mapping from saved source BAM paths to local paths.
            merge: Merge into the current tree (True, default) or replace it (False).
            check_only: If True, only inspect source BAMs and report missing read IDs without loading.
            open_active: If True, lazily open nodes that were open when the tree was saved.
            open_nodes: Optional explicit list of node IDs to lazily open immediately.
            sync_ui: Queue a UI refresh action for any live browser tab (default True).

        Returns:
            Dict with ``nodes_loaded``, ``warnings``, ``missing_reads_by_node``,
            ``total_missing_reads``, ``source_changed_nodes``, ``opened_datasets``, and ``tree``.
        """
        import os

        if isinstance(source, dict):
            tree_payload = source
        else:
            in_path = os.path.abspath(os.path.expanduser(os.fspath(source)))
            with open(in_path, "r", encoding="utf-8") as fh:
                tree_payload = json.load(fh)
        body: Dict[str, Any] = {
            "tree": tree_payload,
            "merge": bool(merge),
            "check_only": bool(check_only),
            "open_active": bool(open_active),
        }
        if path_mapping:
            body["path_mapping"] = {str(k): str(v) for k, v in path_mapping.items()}
        if open_nodes is not None:
            body["open_nodes"] = [str(n) for n in open_nodes]
        res = self._post("/api/popout_tree/import", body)
        if sync_ui and not check_only:
            try:
                self.queue_browser_actions(
                    [
                        {
                            "type": "sync_popout_tree",
                            "opened_datasets": res.get("opened_datasets") or [],
                            "warnings": res.get("warnings") or [],
                            "missing_reads_by_node": res.get("missing_reads_by_node") or {},
                            "total_missing_reads": int(res.get("total_missing_reads") or 0),
                        }
                    ],
                    label="Load pop-out tree",
                )
            except Exception:
                pass
        return res

    def expand_cluster(self, cluster_ids: List[int], chrom: str = None,
                       start: int = None, end: int = None,
                       spanning: Optional[bool] = None, max_reads: int = 500,
                       dataset_id: str = None,
                       sample_seed: str = None) -> dict:
        """Expand clusters to get reads from all datasets matching the pattern."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = f"chrom={chrom}&start={int(start)}&end={int(end)}&spanning={self._spanning_param(spanning)}"
        body = {'cluster_ids': cluster_ids, 'max_reads': max_reads}
        if dataset_id:
            body['dataset_id'] = dataset_id
        if sample_seed:
            body['sample_seed'] = str(sample_seed)
        return self._post(f"/api/cluster_expand?{params}", body)

    def cluster_expand(self, chrom: str, start: int, end: int,
                       cluster_ids: List[int], dataset_id: str,
                       max_reads: int = 500,
                       sample_seed: str = None) -> dict:
        """Alias matching the frontend `clusterExpand` helper."""
        return self.expand_cluster(
            cluster_ids=cluster_ids,
            chrom=chrom,
            start=start,
            end=end,
            dataset_id=dataset_id,
            max_reads=max_reads,
            sample_seed=sample_seed,
        )

    # =========================================================================
    # Filtering (extended)
    # =========================================================================

    def filter_by_peaks(self, peak_regions: list = None, peak_indices: list = None,
                        filter_mode: str = 'either', dataset_id: str = None,
                        chrom: str = None, start: int = None, end: int = None,
                        spanning: Optional[bool] = None, layer: str = None,
                        sample_seed: str = None) -> dict:
        """Filter reads by peak region overlap.

        Args:
            peak_regions: List of peak dicts with 'start', 'end'
            peak_indices: List of peak indices (alternative to peak_regions)
            filter_mode: 'either' (any peak) or 'all' (all peaks)
            layer: Optional annotation layer used for overlap scoring
            sample_seed: Optional seed for reproducible backend working-set caps
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = f"chrom={chrom}&start={int(start)}&end={int(end)}&spanning={self._spanning_param(spanning)}"
        if dataset_id:
            params += f"&dataset_id={dataset_id}"
        body = {'filter_mode': filter_mode}
        if peak_regions:
            body['peak_regions'] = peak_regions
        if peak_indices:
            body['peak_indices'] = peak_indices
        self._add_layer_param(body, layer)
        if sample_seed:
            body['sample_seed'] = str(sample_seed)
        return self._post(f"/api/filter?{params}", body)

    def filter_by_annotations(self, annotation_types: List[str],
                              filter_mode: str = 'has_any',
                              chrom: str = None, start: int = None, end: int = None,
                              dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                              sample_seed: str = None) -> dict:
        """Filter reads by annotation overlap."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        body = {'annotation_types': annotation_types, 'filter_mode': filter_mode,
                'chrom': chrom, 'start': int(start), 'end': int(end)}
        dataset_ids_list = self._list_param(dataset_ids)
        if dataset_ids_list:
            body['dataset_ids'] = dataset_ids_list
        if sample_seed:
            body['sample_seed'] = str(sample_seed)
        return self._post('/api/annotations/filter', body)

    # =========================================================================
    # Annotations (extended)
    # =========================================================================

    def deactivate_annotation(self, file_id: str) -> dict:
        """Deactivate an annotation file from display."""
        return self._post('/api/annotations/deactivate', {'file_id': file_id})

    def deactivate_annotation_file(self, file_id: str) -> dict:
        """Alias matching the frontend API name for deactivating annotations."""
        return self.deactivate_annotation(file_id)

    def delete_annotation(self, file_id: str) -> dict:
        """Remove an annotation file."""
        return self._delete(f'/api/annotations/{file_id}')

    def remove_annotation_file(self, file_id: str) -> dict:
        """Alias matching the frontend API name for removing annotations."""
        return self.delete_annotation(file_id)

    def browse_annotations(self, directory: str) -> list:
        """Browse annotation BigBed files in a local directory."""
        return self._get('/api/annotations/browse', params={'dir': directory}).get('files', [])

    def browse_annotation_files(self, directory: str) -> list:
        """Alias matching the frontend API name for browsing annotation files."""
        return self.browse_annotations(directory)

    def cluster_by_annotations(self, annotation_types: List[str],
                               peak_regions: list = None,
                               method: str = 'combinatorial', k: int = 5,
                               chrom: str = None, start: int = None, end: int = None,
                               dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                               sample_seed: str = None) -> dict:
        """Cluster reads based on annotation overlap patterns."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        body = {'annotation_types': annotation_types, 'method': method, 'k': k,
                'chrom': chrom, 'start': int(start), 'end': int(end)}
        if peak_regions:
            body['peak_regions'] = peak_regions
        dataset_ids_list = self._list_param(dataset_ids)
        if dataset_ids_list:
            body['dataset_ids'] = dataset_ids_list
        if sample_seed:
            body['sample_seed'] = str(sample_seed)
        return self._post('/api/annotations/cluster', body)

    def set_annotation_threshold(self, type_name: str, threshold: float) -> dict:
        """Set display threshold for an annotation type."""
        return self._post('/api/annotations/set_threshold',
                         {'type_name': type_name, 'threshold': threshold})

    # =========================================================================
    # Co-Accessibility (metadata & strip)
    # =========================================================================

    def get_coacc_metadata(self, chrom: str = None, start: int = None,
                           end: int = None, bin_size: int = 0,
                           normalization: str = 'oe',
                           min_coverage: int = 20, signal_type: str = 'accessibility',
                           dataset_id: str = None,
                           dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                           layer: str = None,
                           read_ids: List[str] = None,
                           read_ids_by_dataset: Dict[str, List[str]] = None,
                           sample_seed: str = None) -> dict:
        """Get co-accessibility metadata (n_reads, bins, coverage stats)."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'bin_size': bin_size, 'min_coverage': min_coverage}
        if normalization:
            params['normalization'] = normalization
        if signal_type != 'accessibility':
            params['signal_type'] = signal_type
        dataset_ids_param = self._comma_param(dataset_ids) or dataset_id
        if dataset_ids_param:
            params['dataset_ids'] = dataset_ids_param
        self._add_layer_param(params, layer)
        self._add_read_scope_params(params, read_ids, read_ids_by_dataset)
        if sample_seed:
            params['sample_seed'] = str(sample_seed)
        return self._get('/api/coacc/metadata', params=params)

    def get_coacc_strip(self, chrom: str = None, start: int = None,
                        end: int = None, width: int = 800, height: int = 120,
                        normalization: str = 'oe', scaling: str = 'linear',
                        colormap: str = 'fall', signal_type: str = 'accessibility',
                        dataset_id: str = None,
                        dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                        bin_size: int = 0,
                        min_coverage: int = 20,
                        layer: str = None,
                        read_ids: List[str] = None,
                        read_ids_by_dataset: Dict[str, List[str]] = None,
                        sample_seed: str = None) -> 'PILImage.Image':
        """Get co-accessibility triangular strip as PIL Image."""
        from PIL import Image as PILImageMod
        import io as _io
        content = self.get_coacc_strip_png(
            chrom=chrom,
            start=start,
            end=end,
            width=width,
            height=height,
            normalization=normalization,
            scaling=scaling,
            colormap=colormap,
            bin_size=bin_size,
            min_coverage=min_coverage,
            signal_type=signal_type,
            dataset_id=dataset_id,
            dataset_ids=dataset_ids,
            layer=layer,
            read_ids=read_ids,
            read_ids_by_dataset=read_ids_by_dataset,
            sample_seed=sample_seed,
        )
        return PILImageMod.open(_io.BytesIO(content))

    # =========================================================================
    # DAF-C / Micro-C (extended)
    # =========================================================================

    def load_dafc(self, cool_file: str = None, bigbed_file: str = None) -> dict:
        """Load a .cool/.mcool or DAF-C BigBed file for contact analysis."""
        params = {}
        if cool_file:
            params['cool_file'] = cool_file
        if bigbed_file:
            params['bigbed_file'] = bigbed_file
        return self._post('/api/dafc/load', params=params)

    def get_dafc_status(self) -> dict:
        """Get DAF-C / Micro-C loading status."""
        return self._get('/api/dafc/status')

    def select_dafc_region(self, chrom: str, x_start: int, x_end: int,
                           y_start: int, y_end: int) -> dict:
        """Query a DAF-C/Micro-C selected contact region for contacts and linked reads."""
        return self._get('/api/dafc/select', params={
            'chrom': chrom,
            'x_start': int(x_start),
            'x_end': int(x_end),
            'y_start': int(y_start),
            'y_end': int(y_end),
        })

    def get_dafc_image(self, chrom: str = None, start: int = None,
                       end: int = None, resolution: int = None,
                       normalization: str = 'none',
                       scaling: str = 'log', colormap: str = 'fall',
                       x_start: int = None, x_end: int = None,
                       y_start: int = None, y_end: int = None,
                       vmin: float = None, vmax: float = None) -> 'PILImage.Image':
        """Get DAF-C/Micro-C contact matrix as PIL Image."""
        from PIL import Image as PILImageMod
        import io as _io
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'normalization': normalization, 'scaling': scaling,
                  'colormap': colormap}
        if resolution is not None:
            params['resolution'] = resolution
        for key, value in {
            'x_start': x_start,
            'x_end': x_end,
            'y_start': y_start,
            'y_end': y_end,
            'vmin': vmin,
            'vmax': vmax,
        }.items():
            if value is not None:
                params[key] = value
        r = self._get_response("/api/dafc/matrix/image", params=params, timeout=60)
        return PILImageMod.open(_io.BytesIO(r.content))

    def get_microc_strip(self, chrom: str = None, start: int = None,
                         end: int = None, width: int = 800, height: int = 120,
                         normalization: str = 'none',
                         scaling: str = 'log', colormap: str = 'fall',
                         resolution: int = None, max_distance: int = 100000,
                         focus_start: int = None,
                         focus_end: int = None) -> 'PILImage.Image':
        """Get Micro-C triangular strip as PIL Image."""
        from PIL import Image as PILImageMod
        import io as _io
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end),
                  'width': width, 'height': height, 'normalization': normalization,
                  'scaling': scaling, 'colormap': colormap,
                  'max_distance': max_distance}
        if resolution is not None:
            params['resolution'] = resolution
        if focus_start is not None:
            params['focus_start'] = focus_start
        if focus_end is not None:
            params['focus_end'] = focus_end
        r = self._get_response("/api/microc/matrix/strip", params=params, timeout=60)
        return PILImageMod.open(_io.BytesIO(r.content))

    def get_microc_apa(self, peaks: List[dict] = None, window: int = 10000,
                       resolution: int = None, chrom: str = None,
                       normalization: str = 'oe',
                       anchors: List[int] = None) -> dict:
        """Aggregate Peak Analysis (APA) for Micro-C data.

        Args:
            peaks: List of ``{'start': int, 'end': int}`` peak regions.
            window: Window around each peak-pair intersection in bp.
            resolution: Cooler resolution/bin size. Uses current resolution if omitted.
            chrom: Chromosome (auto-detected if omitted).
            normalization: ``'oe'`` or ``'none'``.
            anchors: Backward-compatible list of point anchors; converted to
                zero-width peak regions when ``peaks`` is omitted.
        """
        if chrom is None:
            region = self.get_region()
            chrom = region['chrom']
        if peaks is None:
            peaks = [{'start': int(a), 'end': int(a)} for a in (anchors or [])]
        params = {'chrom': chrom, 'window': window, 'normalization': normalization}
        if resolution is not None:
            params['resolution'] = resolution
        return self._post('/api/microc/apa', {'peaks': peaks}, params=params)

    def precompute_microc_expected(self, chrom: str = None, resolution: int = None) -> dict:
        """Precompute a chromosome's expected contacts for global O/E.

        Args:
            chrom: Chromosome (default: the current view's).
            resolution: Bin size in bp (default: the loaded resolution).
        """
        if chrom is None:
            chrom = self.get_region()['chrom']
        params = {'chrom': chrom}
        if resolution is not None:
            params['resolution'] = int(resolution)
        return self._post('/api/microc/precompute_expected', params=params)

    def get_microc_expected_status(self) -> dict:
        """Check status of expected value computation."""
        return self._get('/api/microc/expected_status')

    def create_linked_session(self) -> dict:
        """Create a linked split-view session for DAF-C or Micro-C regions."""
        return self._post('/api/linked/session/create')

    def get_linked_sessions(self) -> List[dict]:
        """List active linked split-view sessions."""
        result = self._get('/api/linked/sessions')
        return result.get('sessions', [])

    def list_linked_sessions(self) -> List[dict]:
        """Alias for ``get_linked_sessions``."""
        return self.get_linked_sessions()

    def get_linked_session(self, session_id: str) -> dict:
        """Get linked split-view session state."""
        return self._get(f'/api/linked/session/{session_id}')

    def send_to_linked_session(self, session_id: str, regions: dict = None,
                               read_ids: Sequence[str] = None,
                               contact_mode: str = None,
                               split_view_mode: str = None,
                               chrom: str = None,
                               x_chrom: str = None,
                               y_chrom: str = None,
                               x_start: int = None, x_end: int = None,
                               y_start: int = None, y_end: int = None) -> dict:
        """
        Send a DAF-C/Micro-C region pair to a linked split-view session.

        Args:
            session_id: ID from ``create_linked_session()``
            regions: Optional dict with ``chrom``, ``x_start``, ``x_end``,
                ``y_start``, and ``y_end``
            read_ids: Optional DAF-C read IDs to retain
            contact_mode: Legacy ``'dafc'``/``'microc'`` compatibility field
            split_view_mode: Semantic mode: ``'molecule_linked'``,
                ``'region_independent'``, or ``'coordinate_synced'``
            chrom/x_chrom/y_chrom/x_start/...: Convenience fields used when
                ``regions`` is omitted. ``x_chrom``/``y_chrom`` support
                coordinate-synced or haplotype split views with different
                chromosome names.
        """
        if regions is None:
            base_chrom = chrom or x_chrom or y_chrom
            if base_chrom is None or None in (x_start, x_end, y_start, y_end):
                raise ValueError("Provide regions or chrom/x_start/x_end/y_start/y_end")
            regions = {
                'chrom': base_chrom,
                'x_start': int(x_start),
                'x_end': int(x_end),
                'y_start': int(y_start),
                'y_end': int(y_end),
            }
            if x_chrom:
                regions['x_chrom'] = x_chrom
            if y_chrom:
                regions['y_chrom'] = y_chrom
        body = {
            'regions': regions,
            'read_ids': list(read_ids or []),
        }
        if contact_mode:
            body['contact_mode'] = contact_mode
        if split_view_mode:
            body['split_view_mode'] = split_view_mode
        return self._post(f'/api/linked/session/{session_id}/send', body)

    def get_linked_reads_data(self, session_id: str) -> dict:
        """Get raw linked read data for a split-view session."""
        return self._get('/api/linked/reads/data', params={'session_id': session_id})

    def get_linked_reads_compact(self, session_id: str, region: str,
                                 max_reads: int = 500, sort_by: str = 'x',
                                 hide_terminal_gaps: bool = True,
                                 terminal_gap_threshold: int = 500,
                                 sample_seed: str = None) -> dict:
        """Get linked reads in compact ReadTrack format for region ``'x'`` or ``'y'``."""
        if region not in ('x', 'y'):
            raise ValueError("region must be 'x' or 'y'")
        params = {
            'session_id': session_id,
            'region': region,
            'max_reads': int(max_reads),
            'sort_by': sort_by,
            'hide_terminal_gaps': str(hide_terminal_gaps).lower(),
            'terminal_gap_threshold': int(terminal_gap_threshold),
        }
        if sample_seed:
            params['sample_seed'] = sample_seed
        return self._get('/api/linked/reads/compact', params=params)

    def get_linked_reads_image(self, session_id: str, region: str,
                               max_width: int = 2000,
                               row_height: int = 3) -> 'PILImage.Image':
        """Render linked reads for region ``'x'`` or ``'y'`` as a PIL image."""
        if region not in ('x', 'y'):
            raise ValueError("region must be 'x' or 'y'")
        from PIL import Image as PILImageMod
        import io as _io
        params = {
            'session_id': session_id,
            'region': region,
            'max_width': int(max_width),
            'row_height': int(row_height),
        }
        r = self._get_response('/api/linked/reads/image', params=params, timeout=60)
        return PILImageMod.open(_io.BytesIO(r.content))

    def delete_linked_session(self, session_id: str) -> dict:
        """Delete a linked split-view session."""
        return self._delete(f'/api/linked/session/{session_id}')

    # =========================================================================
    # Primers (extended)
    # =========================================================================

    def get_primer_config(self) -> dict:
        """Get current primer design configuration (FASTA, BLAST DB)."""
        return self._get('/api/primer_config')

    def set_primer_config(self, fasta_path: str = None,
                          blast_db_path: str = None) -> dict:
        """Configure primer design tool."""
        params = {}
        if fasta_path:
            params['fasta_path'] = fasta_path
        if blast_db_path:
            params['blast_db_path'] = blast_db_path
        return self._post('/api/primer_config', params=params)

    def build_primer_blast_db(self, force: bool = False, output_dir: str = None) -> dict:
        """Build/select a local primer BLAST DB from the browser's loaded FASTA."""
        params = {}
        if force:
            params['force'] = True
        if output_dir:
            params['output_dir'] = output_dir
        return self._post('/api/primer_blast_db/build', params=params)

    def get_primers(self) -> list:
        """Get currently designed primers."""
        payload = self._get('/api/primers')
        if not payload.get('success'):
            return []
        if 'pairs' in payload:
            return payload.get('pairs') or []
        if 'quads' in payload:
            return payload.get('quads') or []
        if payload.get('pair'):
            return [payload['pair']]
        return payload.get('primers', [])

    def get_primer_results(self) -> dict:
        """Get the raw latest primer-design result payload."""
        return self._get('/api/primers')

    @staticmethod
    def _primer_csv_cell(value: Any) -> str:
        text = "" if value is None else str(value)
        if text.startswith(("=", "+", "-", "@", "\t", "\r")):
            text = "'" + text
        if any(ch in text for ch in ('"', ",", "\n", "\r")):
            return '"' + text.replace('"', '""') + '"'
        return text

    @classmethod
    def _primer_csv_row(cls, values: Sequence[Any]) -> str:
        return ",".join(cls._primer_csv_cell(value) for value in values)

    @staticmethod
    def _primer_well_name(index: int) -> str:
        rows = "ABCDEFGH"
        plate_index = index % 96
        return f"{rows[plate_index // 12]}{(plate_index % 12) + 1}"

    @staticmethod
    def _primer_pair_from_order_item(item: dict) -> Tuple[str, dict]:
        if isinstance(item.get("pair"), dict):
            return str(item.get("name") or "Primer"), item["pair"]
        return str(item.get("name") or item.get("pair_name") or "Primer"), item

    @classmethod
    def _expand_primer_quads(cls, primers: Sequence[dict]) -> List[dict]:
        """DAF-C/3C quads (``x_pair``/``y_pair``) become their two pairs, named
        like the browser's + Order (``<name>_X``, ``<name>_Y``)."""
        items = []
        for index, item in enumerate(primers or [], start=1):
            if isinstance(item, dict) and (isinstance(item.get("x_pair"), dict) or isinstance(item.get("y_pair"), dict)):
                base = str(item.get("name") or f"Quad_{index}")
                for side in ("x", "y"):
                    pair = item.get(f"{side}_pair")
                    if isinstance(pair, dict):
                        items.append({"name": f"{base}_{side.upper()}", "pair": pair})
            else:
                items.append(item)
        return items

    @classmethod
    def _flatten_primer_order_rows(cls, primers: Sequence[dict]) -> List[dict]:
        rows = []
        for index, item in enumerate(cls._expand_primer_quads(primers), start=1):
            if not isinstance(item, dict):
                continue
            pair_name, pair = cls._primer_pair_from_order_item(item)
            if not isinstance(pair, dict):
                continue
            fwd_seq = pair.get("fwd_seq") or pair.get("forward_seq") or pair.get("forward")
            rev_seq = pair.get("rev_seq") or pair.get("reverse_seq") or pair.get("reverse")
            if not fwd_seq or not rev_seq:
                continue
            if pair_name == "Primer":
                pair_name = f"Primer_{index}"
            rows.extend([
                {"name": f"{pair_name}_F", "sequence": str(fwd_seq), "pair_name": pair_name, "direction": "F"},
                {"name": f"{pair_name}_R", "sequence": str(rev_seq), "pair_name": pair_name, "direction": "R"},
            ])
        return rows

    def format_primer_order(self, primers: Sequence[dict] = None,
                            format: str = "idt") -> dict:
        """Format primers for IDT, Azenta/GENEWIZ, Eurofins, Sigma, generic CSV, or FASTA."""
        if primers is None:
            cart = self.get_primer_cart()
            primers = cart.get("saved_primers") or self.get_primers()
        fmt = str(format or "idt").lower()
        definition = PRIMER_ORDER_FORMATS.get(fmt, PRIMER_ORDER_FORMATS["idt"])
        rows = self._flatten_primer_order_rows(primers)

        if fmt == "fasta":
            content = "\n".join(f">{row['name']}\n{row['sequence']}" for row in rows)
        elif fmt == "eurofins":
            content = "\n".join([
                self._primer_csv_row(["Well", "Oligo Name", "Sequence", "PlateName"]),
                *[
                    self._primer_csv_row([
                        self._primer_well_name(index),
                        row["name"],
                        row["sequence"],
                        f"FiberBrowser_{(index // 96) + 1}",
                    ])
                    for index, row in enumerate(rows)
                ],
            ])
        elif fmt == "sigma":
            content = "\n".join([
                self._primer_csv_row(["Oligo Name", "Sequence", "Scale", "Notes"]),
                *[
                    self._primer_csv_row([row["name"], row["sequence"], "0.025 umol", row["pair_name"]])
                    for row in rows
                ],
            ])
        elif fmt == "generic":
            content = "\n".join([
                self._primer_csv_row(["Name", "Sequence", "Direction"]),
                *[self._primer_csv_row([row["name"], row["sequence"], row["direction"]]) for row in rows],
            ])
        else:
            scale = "25 nmol" if fmt == "genewiz" else "25 nmole"
            purification = "Desalted" if fmt == "genewiz" else "STD"
            content = "\n".join([
                self._primer_csv_row(["Name", "Sequence", "Scale", "Purification"]),
                *[
                    self._primer_csv_row([row["name"], row["sequence"], scale, purification])
                    for row in rows
                ],
            ])

        return {
            "content": content,
            "filename": definition["filename"],
            "mime_type": definition["mime_type"],
        }

    def save_primer_order(self, filepath: str, primers: Sequence[dict] = None,
                          format: str = "idt") -> str:
        """Write a vendor primer-order file and return ``filepath``."""
        order = self.format_primer_order(primers=primers, format=format)
        with open(filepath, "w", encoding="utf-8", newline="") as handle:
            handle.write(order["content"])
            if order["content"] and not order["content"].endswith("\n"):
                handle.write("\n")
        return filepath

    save_primers_order = save_primer_order

    def clear_primers(self) -> dict:
        """Clear all designed primers."""
        return self._delete('/api/primers')

    def get_primer_progress(self) -> dict:
        """Get progress for the active primer design job."""
        return self._get('/api/primer_progress')

    def abort_primer_design(self) -> dict:
        """Abort the active primer design job."""
        return self._post('/api/primer_abort')

    def design_dafc_primers(self, chrom: str, x_start: int, x_end: int,
                            y_start: int, y_end: int, y_chrom: str = None,
                            min_product: int = 5000, max_product: int = 50000,
                            min_tm: float = 55.0, max_tm: float = 65.0,
                            max_results: int = 5,
                            tm_method: str = "primer3",
                            check_tandem_repeats: bool = True,
                            **kwargs) -> dict:
        """Design DAF-C/3C primer pairs for two loci."""
        body = {
            'chrom': chrom,
            'x_start': int(x_start),
            'x_end': int(x_end),
            'y_start': int(y_start),
            'y_end': int(y_end),
            'min_product': min_product,
            'max_product': max_product,
            'min_tm': min_tm,
            'max_tm': max_tm,
            'max_results': max_results,
            'tm_method': tm_method,
            'check_tandem_repeats': check_tandem_repeats,
        }
        if y_chrom:
            body['y_chrom'] = y_chrom
        body.update(kwargs)
        return self._post('/api/design_dafc_primers', body)

    def design_4c_primers(self, chrom: str = None, start: int = None, end: int = None,
                          min_spacing: int = 50, max_spacing: int = 500,
                          min_tm: float = 55.0, max_tm: float = 65.0,
                          max_results: int = 5,
                          tm_method: str = "primer3",
                          check_tandem_repeats: bool = True,
                          **kwargs) -> dict:
        """Design outward-facing 4C primers inside a viewpoint interval."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        body = {
            'chrom': chrom,
            'start': int(start),
            'end': int(end),
            'min_spacing': min_spacing,
            'max_spacing': max_spacing,
            'min_tm': min_tm,
            'max_tm': max_tm,
            'max_results': max_results,
            'tm_method': tm_method,
            'check_tandem_repeats': check_tandem_repeats,
        }
        body.update(kwargs)
        return self._post('/api/design_4c_primers', body)

    def design4c_primers(self, chrom: str, start: int, end: int, **kwargs) -> dict:
        """Alias matching the frontend `design4cPrimers` helper."""
        return self.design_4c_primers(chrom=chrom, start=start, end=end, **kwargs)

    # =========================================================================
    # Datasets (extended)
    # =========================================================================

    def merge_datasets(self, dataset_ids: List[str],
                       merged_label: str = None,
                       *, safety_checkpoint: bool = True) -> dict:
        """Merge multiple datasets into one combined view."""
        receipt = None
        if safety_checkpoint:
            receipt = self._maybe_safety_checkpoint(
                "Before merging datasets",
                reason="before_merge",
                wait_for_browser=True,
                timeout=30.0,
                skip_if_empty=True,
            )
        body = {'dataset_ids': dataset_ids}
        if merged_label:
            body['label'] = merged_label
        hdrs = self._safety_mutation_headers(receipt)
        try:
            if hdrs:
                return self._post('/api/datasets/merge', body, headers=hdrs)
            return self._post('/api/datasets/merge', body)
        except BaseException:
            self._release_protection_best_effort(receipt)
            raise

    def unmerge_datasets(self, dataset_id: str, *, safety_checkpoint: bool = True) -> dict:
        """Unmerge a previously merged dataset."""
        receipt = None
        if safety_checkpoint:
            receipt = self._maybe_safety_checkpoint(
                f"Before unmerging dataset {dataset_id}",
                reason="before_merge",
                wait_for_browser=True,
                timeout=30.0,
                skip_if_empty=True,
            )
        hdrs = self._safety_mutation_headers(receipt)
        try:
            if hdrs:
                return self._post('/api/datasets/unmerge', {'dataset_id': dataset_id}, headers=hdrs)
            return self._post('/api/datasets/unmerge', {'dataset_id': dataset_id})
        except BaseException:
            self._release_protection_best_effort(receipt)
            raise

    def unmerge_dataset(self, dataset_id: str, *, safety_checkpoint: bool = True) -> dict:
        """Alias matching the frontend API name for unmerging one dataset."""
        return self.unmerge_datasets(dataset_id, safety_checkpoint=safety_checkpoint)

    # =========================================================================
    # Dataset Catalog / Remote Sources
    # =========================================================================

    def get_catalog(self) -> dict:
        """Get the configured dataset catalog, if the server was launched with one."""
        return self._get('/api/catalog')

    def catalog_load(self, group_index: int) -> dict:
        """Load a catalog dataset group into the current browser session."""
        return self._post('/api/catalog/load', params={'group_index': int(group_index)})

    def catalog_unload(self, group_index: int) -> dict:
        """Unload a catalog dataset group from the current browser session."""
        return self._post('/api/catalog/unload', params={'group_index': int(group_index)})

    def catalog_track_load(self, track_index: int) -> dict:
        """Load a catalog orthogonal track into the current browser session."""
        return self._post('/api/catalog/tracks/load', params={'track_index': int(track_index)})

    def catalog_track_unload(self, track_index: int) -> dict:
        """Unload a catalog orthogonal track from the current browser session."""
        return self._post('/api/catalog/tracks/unload', params={'track_index': int(track_index)})

    def get_s3_status(self) -> dict:
        """Get S3 support/configuration status."""
        return self._get('/api/s3/status')

    def configure_s3(self, profile: str = None, region: str = None,
                     endpoint_url: str = None) -> dict:
        """Configure S3 or S3-compatible storage access for this server."""
        params = {}
        if profile:
            params['profile'] = profile
        if region:
            params['region'] = region
        if endpoint_url:
            params['endpoint_url'] = endpoint_url
        return self._post('/api/s3/configure', params=params)

    def test_s3_access(self, url: str) -> dict:
        """Test access to an S3 URL such as ``s3://bucket/key``."""
        return self._get('/api/s3/test', params={'url': url})

    def list_s3_bucket(self, bucket: str, prefix: str = '',
                       max_keys: int = 100) -> dict:
        """List objects in an S3 bucket/prefix."""
        return self._get('/api/s3/list', params={
            'bucket': bucket,
            'prefix': prefix,
            'max_keys': int(max_keys),
        })

    def get_presigned_url(self, url: str, expiration: int = 3600) -> dict:
        """Generate a temporary presigned URL for an S3 object."""
        return self._get('/api/s3/presign', params={
            'url': url,
            'expiration': int(expiration),
        })

    def get_ucsc_curated(self, genome: str) -> dict:
        """Get curated UCSC tracks for a genome."""
        return self._get('/api/ucsc/curated', params={'genome': genome})

    def search_ucsc_tracks(self, genome: str, query: str) -> dict:
        """Search UCSC tracks for a genome."""
        return self._get('/api/ucsc/search', params={'genome': genome, 'query': query})

    def browse_ucsc_tracks(self, genome: str) -> dict:
        """Browse UCSC tracks grouped by category for a genome."""
        return self._get('/api/ucsc/browse', params={'genome': genome})

    def get_encode_facets(self, genome: str) -> dict:
        """Get ENCODE search facets for a genome."""
        return self._get('/api/encode/facets', params={'genome': genome})

    def search_encode(self, genome: str, assay: str = None, target: str = None,
                      biosample: str = None, query: str = None,
                      limit: int = 25) -> dict:
        """Search ENCODE bigWig tracks."""
        params = {'genome': genome, 'limit': int(limit)}
        if assay:
            params['assay'] = assay
        if target:
            params['target'] = target
        if biosample:
            params['biosample'] = biosample
        if query:
            params['query'] = query
        return self._get('/api/encode/search', params=params)

    def get_chipatlas_status(self) -> dict:
        """Get ChIP-Atlas metadata loading status."""
        return self._get('/api/chipatlas/status')

    def get_chip_atlas_status(self) -> dict:
        """Acronym-preserving alias for `get_chipatlas_status`."""
        return self.get_chipatlas_status()

    def get_chipatlas_facets(self, genome: str) -> dict:
        """Get ChIP-Atlas facets for a genome."""
        return self._get('/api/chipatlas/facets', params={'genome': genome})

    def get_chip_atlas_facets(self, genome: str) -> dict:
        """Acronym-preserving alias for `get_chipatlas_facets`."""
        return self.get_chipatlas_facets(genome)

    def search_chipatlas(self, genome: str,
                         antigen_class: str = None,
                         antigen: str = None,
                         cell_type_class: str = None,
                         cell_type: str = None,
                         limit: int = 25) -> dict:
        """Search ChIP-Atlas tracks."""
        params = {'genome': genome, 'limit': int(limit)}
        if antigen_class:
            params['antigen_class'] = antigen_class
        if antigen:
            params['antigen'] = antigen
        if cell_type_class:
            params['cell_type_class'] = cell_type_class
        if cell_type:
            params['cell_type'] = cell_type
        return self._get('/api/chipatlas/search', params=params)

    def search_chip_atlas(self, *args, **kwargs) -> dict:
        """Acronym-preserving alias for `search_chipatlas`."""
        return self.search_chipatlas(*args, **kwargs)

    def diagnose_bam(self, bam_path: str = None, dataset_idx: int = None,
                     chrom: str = None, limit: int = 10) -> dict:
        """Diagnose BAM file tags and capabilities."""
        params = {'limit': limit}
        if bam_path:
            params['bam_path'] = bam_path
        if dataset_idx is not None:
            params['dataset_idx'] = dataset_idx
        if chrom:
            params['chrom'] = chrom
        return self._get('/api/diagnose_bam', params=params)

    # =========================================================================
    # Overlays (extended)
    # =========================================================================

    def get_overlay_marks(self, overlay_id: str, chrom: str = None,
                          start: int = None, end: int = None) -> dict:
        """Get modification marks from an overlay for a region."""
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params = {'chrom': chrom, 'start': int(start), 'end': int(end)}
        return self._get(f'/api/overlays/{overlay_id}/marks', params=params)

    # =========================================================================
    # Utility (extended)
    # =========================================================================

    def get_cache_status(self) -> dict:
        """Get cache directory and per-genome cache status."""
        return self._get('/api/cache/status')

    # =========================================================================
    # Rendering
    # =========================================================================

    def render(self, chrom: str = None, start: int = None, end: int = None,
               dataset_id: str = None,
               dataset_ids: Optional[Union[str, Sequence[str]]] = None,
               tracks: Optional[Sequence[str]] = None,
               width: int = None,
               row_height: int = None,
               max_reads: int = None,
               sample_seed: str = None,
               use_clusters: bool = None,
               cluster_order: Optional[Dict[str, List[int]]] = None,
               read_sort_order: Optional[Dict[str, List[str]]] = None,
               show_layers: bool = None,
               show_mods: bool = None,
               show_fire: bool = None,
               show_cigar: bool = None,
               spanning_only: bool = None,
               sort_by: str = None,
               n_clusters: int = None,
               title: str = None,
               cluster_order_scope: str = None,
               **kwargs) -> 'PILImage.Image':
        """Render the browser's view of a region as a PIL Image, headlessly.

        Drawn on the server in Python (no browser needed), from the open
        browser tab's state if there is one, else the browser's defaults.
        :meth:`figure` / :meth:`save_view` add sessions, SVG/PDF and scale.
        Pass ``engine="numpy"`` for the legacy compositor.

        If ``chrom``/``start``/``end`` are omitted, the current viewport is used
        (requires the browser to have navigated to a region first).

        Args:
            chrom: Chromosome name
            start: Start position
            end: End position
            dataset_id: Single dataset to render (default: browser's first/current dataset)
            dataset_ids: Render multiple datasets stacked
            tracks: Track types, e.g. ["axis", "meta", "peaks", "reads", "genes"]
            width: Image width in pixels
            row_height: Pixels per read row
            max_reads: Max display reads to render
            sample_seed: Seed for reproducible display sampling and k-means sort
            title: Title text above the composite
            use_clusters: Draw reads in stored cluster bands from a prior
                ``cluster_all`` call.
            cluster_order: Explicit per-dataset cluster draw order, e.g.
                ``{"primary": [2, 0, 1]}``.
            cluster_order_scope: For datasets without an explicit order:
                ``"shared"`` (the server's default) draws every dataset's
                clusters in one shared similarity order, so cluster 2 sits in
                the same place in each; ``"per_panel"`` orders each on its own.
            read_sort_order: Explicit per-dataset read order. Highest priority;
                use ``get_browser_order()`` to mirror the current screen order.
            spanning_only: Only show spanning reads
            sort_by: "accessibility" or "kmeans" fallback sort
            n_clusters: K for ad-hoc k-means sort
            show_layers: Render explicit TF/nuc/FIRE/deam layer calls
            show_mods: Show methylation/deamination marks
            show_fire: Show FIRE overlay
            show_cigar: Show mismatches/indels
            **kwargs: Additional advanced options forwarded to ``/api/render``
                such as ``quality_shading``, ``subnuc_threshold``, ``colors``,
                and ``tf_overlay``.

        Returns:
            PIL Image
        """
        from PIL import Image as PILImageMod
        import io as _io

        # Auto-detect region from viewport if not specified
        if chrom is None:
            region = self.get_region()
            chrom = region['chrom']
            start = region['start']
            end = region['end']

        payload = {'chrom': chrom, 'start': int(start), 'end': int(end),
                   'format': 'png'}
        explicit_options = {
            'dataset_id': dataset_id,
            'dataset_ids': self._list_param(dataset_ids),
            'tracks': list(tracks) if tracks is not None else None,
            'width': int(width) if width is not None else None,
            'row_height': int(row_height) if row_height is not None else None,
            'max_reads': int(max_reads) if max_reads is not None else None,
            'sample_seed': str(sample_seed) if sample_seed else None,
            'use_clusters': use_clusters,
            'cluster_order': cluster_order,
            'read_sort_order': read_sort_order,
            'cluster_order_scope': ({'per-panel': 'per_panel'}.get(cluster_order_scope, cluster_order_scope)
                                    if cluster_order_scope is not None else None),
            'show_layers': show_layers,
            'show_mods': show_mods,
            'show_fire': show_fire,
            'show_cigar': show_cigar,
            'spanning_only': spanning_only,
            'sort_by': sort_by,
            'n_clusters': int(n_clusters) if n_clusters is not None else None,
            'title': title,
        }
        payload.update({k: v for k, v in explicit_options.items() if v is not None})
        payload.update(kwargs)
        payload.pop('format', None)  # Always PNG for render() — use save_figure for other formats

        try:
            r = self._post_response("/api/render", data=payload, timeout=120)
        except requests.exceptions.HTTPError as exc:
            # Say what the server said (a refused track, a bad region), not just the status.
            message = None
            try:
                message = exc.response.json().get('error')
            except Exception:  # noqa: BLE001
                pass
            if message:
                raise RuntimeError(message) from None
            raise

        if r.headers.get('content-type', '').startswith('application/json'):
            # Error response
            data = r.json()
            raise RuntimeError(data.get('error', 'Render failed'))

        return PILImageMod.open(_io.BytesIO(r.content))

    # ------------------------------------------------------------------
    # Figures identical to the browser (Export button parity)
    # ------------------------------------------------------------------

    def get_live_view(self) -> dict:
        """What the open browser tab shows (region, track-area size, age)."""
        return self._get("/api/render/live_state")

    def figure(self, region: str = None, *, chrom: str = None, start: int = None,
               end: int = None, session: Union[str, dict] = None,
               load_session: bool = False, format: str = 'png', scale: float = 2.0,
               width: int = None, height: int = None, title: str = None,
               include_title: bool = False, include_coords: bool = False,
               expand_read_tracks: bool = True, match_read_counts: bool = False,
               match_ui_size: bool = True,
               show_nudges: bool = False, timeout_ms: int = None,
               engine: str = 'headless', source: str = 'auto',
               row_height: float = None, max_reads: Union[int, Dict[str, int]] = None,
               dataset_ids: Optional[Union[str, Sequence[str]]] = None,
               spanning_only: Optional[bool] = None, sample_seed: Optional[str] = None,
               hide_tracks: Optional[Union[str, Sequence[str]]] = None,
               annotations: Optional[dict] = None,
               page_size: Any = None, page_fit: Optional[str] = None,
               min_font_pt: Optional[float] = None, raster_dpi: Optional[float] = None,
               pdf_fonts: Optional[str] = None,
               return_manifest: bool = False, manifest_read_ids: bool = False,
               meta_locus: Optional[Union[dict, str]] = None,
               tracks: Optional[Union[str, Sequence[str]]] = None,
               metaprofile_axis: Optional[dict] = None) -> bytes:
        """Render a figure of the browser's view (Export button equivalent).

        By default this is the open browser's current view: same panels,
        clusters, colors, layers and tracks. Pass ``region`` (``"chr1:1-2000"``)
        to render another region with that same setup, or ``session`` (a path
        or a session dict) to render a saved session instead.

        Args:
            format: ``"png"``, ``"svg"`` or ``"pdf"``.
            scale: Output pixels per screen pixel for PNG (2 = retina, 4 = print).
            width, height: Track-area size in screen pixels (default: the
                browser tab's size).
            include_title, title, include_coords: Optional title above and
                coordinates below, as in the Export panel.
            expand_read_tracks: Show every read row of scrolling read tracks.
            match_read_counts: Same number of reads in every sample.
            match_ui_size: Browser engine: draw at the session's UI size (a 150%
                UI gives 150% text, labels, rows and lines); False: at 100%.
            load_session: When the session's datasets are not loaded here,
                load them first (replaces what the browser shows).

            engine: ``"headless"`` (default) draws the browser's view in Python on
                the server: no browser needed, works from a session or with no
                browser open (``source="defaults"``). ``"browser"`` drives the
                real app in headless Chromium (needs Node + Playwright).
            source: Headless engine: ``"auto"`` (session if given, else the open
                tab, else defaults), ``"session"``, ``"current"`` or ``"defaults"``.
            row_height, max_reads, dataset_ids: Headless engine: read row height
                in px, reads per panel, and which datasets to draw. ``max_reads``
                may be a dict of per-panel caps keyed by dataset id, panel id or
                dataset label (``{"ds1": 200, "ds2": 150}``).

        Scripted-figure options (headless engine; each is left out of the
        request unless given, so the view renders as before; a session's
        ``headless_figure`` block can set the same options, and these win):
            spanning_only: Only reads spanning the region (else the view's setting).
            sample_seed: Seed for which reads are sampled when a panel has more
                reads than it draws (else the view's ``analysisSampleSeed``).
            hide_tracks: Rows to leave out of every panel, e.g. ``["sv"]`` for the
                "SV · in loaded reads" strip, ``"coverage"``, ``"axis"``,
                ``"gene"``, ``"header"``; ``"sv_marks"`` also turns off the
                per-read SV marks (the browser's SV display switch).
            tracks: Only these rows (headless engine), e.g. ``["axis", "genes", "reads"]``. Charts the browser
                draws itself (``"plots"``, ``"gallery"``, ``"quantify"``, ``"panels"``, ``"hub"``) are refused
                with a message saying where to export them and which methods give their numbers.
            annotations: BED overlay, opening-width classes and side statistics
                (see docs/jupyter-api.md, "Scripted figures (headless)").
            page_size, page_fit: Physical page size (``"180x120mm"``, ``"7x5in"``,
                ``(180, 120, "mm")``) and how the figure fits it: ``"contain"``
                (default; uniform scale, top-left), ``"width"`` (fill the width;
                height follows), ``"height"`` or ``"stretch"``.
            min_font_pt: Smallest text size on the page, in final points.
            raster_dpi: Read rasters (and the whole PNG) at this resolution.
            pdf_fonts: ``"truetype"`` embeds TrueType fonts (matplotlib's
                pdf.fonttype 42); default ``"standard"`` (base-14 Helvetica).
            return_manifest: Return ``(bytes, manifest)``; the manifest lists each
                panel's drawn read count, cluster sizes and annotation statistics
                (``manifest_read_ids=True`` adds the drawn read ids in order).
            meta_locus: Pooled loci (a meta-locus): ``{"bed": "sites.bed", "anchor":
                "start" | "centre" | "end", "flank_bp": 2000, "datasets": [...], "seed": 1,
                "count": 2000}`` or a pool id (``start_meta_locus_pool``). Reads are drawn
                aligned on the anchor (minus-strand sites flipped, as the browser does)
                on the relative axis; each panel draws its whole share of the working set
                (the browser's working set for that pool, seed and count; ``max_reads``
                caps it). A session saved on a meta-locus view brings its own. The
                manifest's ``meta_locus`` block records the BED sha256, anchor, flank,
                datasets, pool size, seed, count and spec hash. See docs/jupyter-api.md,
                "Pooled loci (meta-locus) from Python and the command line".
            metaprofile_axis: The metaprofiles' x-axis for this figure, over the view's own
                (:meth:`set_metaprofile_axis`): ``{"mode": "relative", "anchor": "tss" | "gene-end" |
                "centre" | "position", "gene": id, "position": bp, "ruler": True, "ruler_height": 20}``.
                A relative axis draws a normal x-axis under each metaprofile in its own band
                (``ruler_height`` px, 14-48): the row grows by the band and the plot keeps its height,
                as in the browser. ``"ruler": False`` leaves the band out.

        Returns:
            The file bytes (``(bytes, manifest)`` with ``return_manifest``).
        """
        if engine == 'headless':
            # Only coordinates the caller gave: otherwise the server takes the
            # region from the session, the open tab, or its last view.
            body = {'format': format, 'scale': float(scale), 'engine': 'headless', 'source': source}
            if region is not None:
                body['region'] = region
            for key, value in (('chrom', chrom), ('start', start), ('end', end)):
                if value is not None:
                    body[key] = value if key == 'chrom' else int(value)
            if load_session:
                body['load_session'] = True
            per_dataset = dict(max_reads) if isinstance(max_reads, dict) else None
            if isinstance(hide_tracks, str):
                hide_tracks = [t for t in hide_tracks.replace(',', ' ').split() if t]
            optional = {'width': width, 'title': title if (include_title or title) else None,
                        'include_coords': include_coords or None,
                        'row_height': row_height, 'max_reads': None if per_dataset is not None else max_reads,
                        'max_reads_by_dataset': per_dataset,
                        'dataset_ids': self._list_param(dataset_ids),
                        'spanning_only': spanning_only, 'sample_seed': sample_seed,
                        'hide_tracks': list(hide_tracks) if hide_tracks is not None else None,
                        'annotations': annotations, 'page_size': page_size, 'page_fit': page_fit,
                        'min_font_pt': min_font_pt, 'raster_dpi': raster_dpi, 'pdf_fonts': pdf_fonts,
                        'manifest': True if return_manifest else None,
                        'manifest_read_ids': True if (return_manifest and manifest_read_ids) else None,
                        'meta_locus': self._meta_locus_param(meta_locus),
                        'tracks': ([t for t in tracks.replace(',', ' ').split() if t] if isinstance(tracks, str)
                                   else list(tracks)) if tracks is not None else None,
                        'metaprofile_axis': dict(metaprofile_axis) if metaprofile_axis is not None else None}
            body.update({k: v for k, v in optional.items() if v is not None})
            if session is not None:
                body['source'] = 'session'
                if isinstance(session, dict):
                    body['session'] = session
                else:
                    import os
                    with open(os.path.expanduser(str(session)), encoding='utf-8') as handle:
                        body['session'] = json.load(handle)
            r = self._http_session().post(f"{self.url}/api/render", json=body, timeout=300)
            if return_manifest and r.status_code == 200:
                import base64
                reply = r.json()
                if 'figure_b64' in reply:
                    return base64.b64decode(reply['figure_b64']), reply.get('manifest') or {}
            if r.status_code != 200 or r.headers.get('content-type', '').startswith('application/json'):
                try:
                    message = r.json().get('error')
                except Exception:
                    message = r.text[:300]
                raise RuntimeError(message or f'Figure render failed ({r.status_code})')
            return r.content
        if engine != 'browser':
            raise ValueError("engine must be 'headless' or 'browser'")
        headless_only = {'meta_locus': meta_locus, 'spanning_only': spanning_only, 'sample_seed': sample_seed, 'hide_tracks': hide_tracks,
                         'tracks': tracks,
                         'annotations': annotations, 'page_size': page_size, 'page_fit': page_fit,
                         'min_font_pt': min_font_pt, 'raster_dpi': raster_dpi, 'pdf_fonts': pdf_fonts,
                         'return_manifest': return_manifest or None, 'metaprofile_axis': metaprofile_axis}
        named = sorted(k for k, v in headless_only.items() if v is not None)
        if named:
            raise ValueError(f"{', '.join(named)}: headless-engine options; use engine='headless'")
        # engine='browser': the real app in headless Chromium (Node + Playwright).
        body: Dict[str, Any] = {
            'format': format, 'scale': float(scale),
            'include_title': include_title, 'include_coords': include_coords,
            'expand_read_tracks': expand_read_tracks, 'match_read_counts': match_read_counts,
            'match_ui_size': match_ui_size, 'show_nudges': show_nudges,
        }
        optional = {'region': region, 'chrom': chrom, 'start': start, 'end': end,
                    'width': width, 'height': height, 'title': title, 'timeout_ms': timeout_ms}
        body.update({k: v for k, v in optional.items() if v is not None})
        if session is not None:
            body['source'] = 'session'
            body['load_session'] = load_session
            if isinstance(session, dict):
                body['session'] = session
            else:
                # Read it here: the server may be another machine.
                import os
                with open(os.path.expanduser(str(session)), encoding='utf-8') as handle:
                    body['session'] = json.load(handle)
        # Server waits up to settle + export + start-up; allow a bit more.
        settle_ms = timeout_ms or 30_000
        http_timeout = (settle_ms + max(30_000, settle_ms) + 60_000) / 1000
        # Not _post_response: keep the server's error message on 4xx/5xx.
        r = self._http_session().post(f"{self.url}/api/render/figure", json=body, timeout=http_timeout)
        if r.status_code != 200 or r.headers.get('content-type', '').startswith('application/json'):
            try:
                message = r.json().get('error')
            except Exception:
                message = r.text[:300]
            raise RuntimeError(message or f'Figure render failed ({r.status_code})')
        return r.content

    def recluster_session(self, session: Union[str, dict], *, method: str = 'kmeans', k: int = 5,
                          seed: str = 'fiberbrowser-analysis', features: Optional[Sequence] = None,
                          feature_mode: str = 'accessibility', balance_windows: bool = True,
                          max_reads: Optional[int] = None, dataset_ids: Optional[Sequence[str]] = None,
                          region: Optional[str] = None, load_session: bool = True,
                          out_session: Optional[str] = None, out_tsv: Optional[str] = None,
                          meta_locus: Optional[Union[dict, str]] = None,
                          features_relative: Optional[Sequence] = None, anchor_window: Optional[int] = None,
                          saved_read_filters: str = 'auto') -> dict:
        """Re-cluster a saved session's panels on the data it points at, reproducibly.

        Cluster assignments in a session are keyed by read name, so they are lost when the
        session's files change (re-called or deduplicated data). This clusters the view's
        region again through the browser's joint region clustering with ``balance_windows``
        (one pooled fit, each panel contributing equally; k-means/minibatch), assigns every
        read covering the features, and stores the result in a copy of the session, ready
        for :meth:`figure`. The same seed, data and options give the same assignments.
        Labels are canonical: 0 is the largest cluster over all panels.

        Args:
            session: A session dict or a path to a session JSON file.
            method, k, seed: Clustering method (``kmeans``, ``minibatch``, ``combinatorial``,
                ``binary``, ``graph``, ``agglom``, ``hdbscan``), cluster count and seed.
            features: Absolute ``(start, end)`` intervals in the region to cluster on (e.g. the
                rows of a BED); default: the whole region as one feature. Only reads covering
                every feature are clustered (and then shown).
            feature_mode: Per-feature signal (default ``"accessibility"``; also ``"tf"``, ...).
            max_reads: Reads per panel to cluster (seeded sample); default all.
            dataset_ids: Only these panels (dataset ids, panel ids or labels).
            saved_read_filters: A panel's saved read filter: ``"auto"`` (default) applies it unless
                none of its reads is in the data (a data swap; reported per panel as
                ``saved_read_filter``), ``"apply"`` always, ``"ignore"`` never. Reads hidden in a
                panel (Hide read) are never clustered.
            region: Cluster another region than the session's view (``"chr1:1-2000"``).
            out_session: Also write the updated session JSON here.
            out_tsv: Also write the assignments here (panel, dataset, label, read, cluster) and
                per-cluster read counts next to it (``<name>.counts.tsv``).
            meta_locus: Re-cluster a meta-locus view: a spec (``{"bed", "anchor", "flank_bp",
                "datasets", "seed", "count"}``) or a pool id; ``session`` may then be None. A
                session saved on a meta-locus view brings its own. Its working set (the
                read-site pairs of that seed and count) is clustered on ``features_relative``
                (``[(from, to), ...]`` bp from the anchor; default the anchor
                +- ``anchor_window``, 500 bp). The TSV then also has each row's read-site key,
                read name, site, site name, contig and strand.

        Returns:
            ``{"session": updated session, "results": [per panel: assignments, cluster_counts,
            ...], "cluster": the parameters and counts (also in session["headless_cluster"])}``.
        """
        import os
        if session is not None and not isinstance(session, dict):
            with open(os.path.expanduser(str(session)), encoding='utf-8') as handle:
                session = json.load(handle)
        if session is None and meta_locus is None:
            raise ValueError("Pass session, or meta_locus for a meta-locus view")
        body = {'session': session, 'load_session': bool(load_session and session is not None), 'method': method, 'k': int(k),
                'seed': str(seed), 'feature_mode': feature_mode, 'balance_windows': bool(balance_windows)}
        if saved_read_filters != 'auto':
            body['saved_read_filters'] = str(saved_read_filters)
        if features is not None:
            body['features'] = [[int(a), int(b)] for a, b in features]
        optional = {'max_reads': max_reads, 'dataset_ids': self._list_param(dataset_ids), 'region': region,
                    'meta_locus': self._meta_locus_param(meta_locus),
                    'features_relative': [[int(a), int(b)] for a, b in features_relative] if features_relative else None,
                    'anchor_window': int(anchor_window) if anchor_window is not None else None}
        body.update({key: value for key, value in optional.items() if value is not None})
        r = self._http_session().post(f"{self.url}/api/render/cluster", json=body, timeout=1800)
        reply = r.json() if r.headers.get('content-type', '').startswith('application/json') else {}
        if r.status_code != 200:
            raise RuntimeError(reply.get('error') or r.text[:300] or f'Clustering failed ({r.status_code})')
        if out_session:
            with open(out_session, 'w', encoding='utf-8') as handle:
                json.dump(reply['session'], handle, indent=1)
        if out_tsv:
            self.write_cluster_tsv(reply['results'], out_tsv)
        return reply

    @staticmethod
    def _meta_locus_param(meta_locus) -> Optional[Union[dict, str]]:
        """A meta-locus spec for the server: ``datasets`` as a list, ``bed`` as an absolute path."""
        if meta_locus is None or isinstance(meta_locus, str):
            return meta_locus
        import os
        spec = dict(meta_locus)
        if isinstance(spec.get('datasets'), str):
            spec['datasets'] = [d for d in spec['datasets'].replace(',', ' ').split() if d]
        for key in ('bed', 'bed_path'):
            if spec.get(key):
                spec[key] = os.path.abspath(os.path.expanduser(str(spec[key])))
        return spec

    @staticmethod
    def write_cluster_tsv(results: Sequence[dict], path: str) -> Tuple[str, str]:
        """Write :meth:`recluster_session` results: assignments to ``path``, per-cluster
        read counts to ``<path without .tsv>.counts.tsv``. Returns both paths."""
        base = path[:-4] if path.endswith('.tsv') else path
        counts_path = base + '.counts.tsv'
        # A meta-locus view: each row is a read-site pair; its key, name, site and real place follow.
        meta = any(r.get('sites') for r in results)
        site_cols = ('read_site_key', 'read_name', 'site', 'site_name', 'site_chrom', 'site_strand')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write("panel\tdataset_id\tdataset_label\tread_id\tcluster"
                         + ("\t" + "\t".join(site_cols) if meta else "") + "\n")
            for r in results:
                sites = r.get('sites') or {}
                for rid, label in r['assignments'].items():
                    extra = ""
                    if meta:
                        st = sites.get(rid) or {}
                        extra = "\t" + "\t".join(str(st.get(k, "")) for k in
                                                  ('key', 'read_name', 'site', 'site_name', 'chrom', 'strand'))
                    handle.write(f"{r['state_key']}\t{r['dataset_id']}\t{r['label']}\t{rid}\t{label}{extra}\n")
        with open(counts_path, 'w', encoding='utf-8') as handle:
            handle.write("panel\tdataset_id\tdataset_label\tcluster\treads\tfraction\n")
            for r in results:
                total = sum(r['cluster_counts'].values()) or 1
                for label, n in r['cluster_counts'].items():
                    handle.write(f"{r['state_key']}\t{r['dataset_id']}\t{r['label']}\t{label}\t{n}\t{n / total:.4f}\n")
        return path, counts_path

    @staticmethod
    def _parse_region_string(region: str) -> tuple:
        """'chr1:1,000-2,000' -> ('chr1', 1000, 2000)."""
        import re as _re
        match = _re.match(r"^\s*([^:\s]+):([\d,]+)-([\d,]+)\s*$", str(region))
        if not match:
            raise ValueError(f"Region must look like chr1:1,000-2,000, got {region!r}")
        start, end = int(match.group(2).replace(",", "")), int(match.group(3).replace(",", ""))
        if end <= start:
            raise ValueError(f"Region end must be after start: {region!r}")
        return match.group(1), start, end

    def render_view(self, region: str = None, **kwargs) -> 'PILImage.Image':
        """:meth:`figure` as a PIL image (PNG), e.g. for display in Jupyter."""
        from PIL import Image as PILImageMod
        import io as _io
        kwargs['format'] = 'png'
        return PILImageMod.open(_io.BytesIO(self.figure(region, **kwargs)))

    def save_view(self, filepath: str, region: str = None, **kwargs) -> str:
        """Save :meth:`figure` to a file; the format follows the extension
        (``.png``, ``.svg``, ``.pdf``).

        Example::

            b.save_view("fig1a.pdf")                          # what the browser shows
            b.save_view("fig1b.png", "chr11:5,225,000-5,230,000", scale=4)
            b.save_view("fig1c.svg", session="figure1.json")
        """
        import os
        ext = os.path.splitext(filepath)[1].lower().lstrip('.')
        if ext in ('png', 'svg', 'pdf'):
            kwargs['format'] = ext
        else:
            kwargs.setdefault('format', 'png')
        data = self.figure(region, **kwargs)
        manifest = None
        if isinstance(data, tuple):  # return_manifest=True
            data, manifest = data
        with open(filepath, 'wb') as f:
            f.write(data)
        return (filepath, manifest) if manifest is not None else filepath

    def save_figure(self, filepath: str, **render_kwargs) -> str:
        """Render the browser's view headlessly (see :meth:`render`) and save it.

        :meth:`save_view` is the same with session and scale options.

        Format is inferred from the file extension:
        ``.png`` → PNG, ``.pdf`` → PDF, ``.svg`` → SVG.

        Args:
            filepath: Output file path (e.g. ``"figure.png"``, ``"fig.pdf"``,
                ``"output.svg"``)
            **render_kwargs: Forwarded to :meth:`render` / ``/api/render``.
                Common options: ``width``, ``row_height``, ``max_reads``,
                ``show_mods``, ``show_fire``, ``title``, ``dpi`` (for PDF/SVG).

        Returns:
            The filepath written.

        Example::

            # High-res PNG with modification marks
            b.save_figure("region.png", width=3000, row_height=4, show_mods=True)

            # PDF for publication
            b.save_figure("figure.pdf", width=2000, dpi=300, show_mods=True, title="Gene X")

            # SVG
            b.save_figure("figure.svg", width=2000)
        """
        import os

        ext = os.path.splitext(filepath)[1].lower()
        fmt_map = {'.png': 'png', '.pdf': 'pdf', '.svg': 'svg'}
        fmt = fmt_map.get(ext, 'png')

        if fmt in ('pdf', 'svg'):
            # Request format directly from server
            chrom = render_kwargs.pop('chrom', None)
            start = render_kwargs.pop('start', None)
            end = render_kwargs.pop('end', None)

            if chrom is None:
                region = self.get_region()
                chrom = region['chrom']
                start = region['start']
                end = region['end']

            payload = {'chrom': chrom, 'start': int(start), 'end': int(end),
                       'format': fmt}
            payload.update(render_kwargs)

            r = self._post_response("/api/render", data=payload, timeout=120)

            if r.headers.get('content-type', '').startswith('application/json'):
                data = r.json()
                raise RuntimeError(data.get('error', 'Render failed'))

            with open(filepath, 'wb') as f:
                f.write(r.content)
        else:
            img = self.render(**render_kwargs)
            img.save(filepath)

        return filepath

    # =========================================================================
    # 3.1 features: read filters, layer colours, Quantify a window, Plots,
    # meta-locus, Find sequence, recent genomes, runs
    # =========================================================================

    @staticmethod
    def _camel_keys(values: Optional[dict]) -> dict:
        """snake_case keys to the browser's camelCase (``group_by`` -> ``groupBy``); camelCase keys pass as given."""
        out = {}
        for key, value in (values or {}).items():
            parts = str(key).split("_")
            out[parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:]) if len(parts) > 1 else key] = value
        return out

    def _settings_snapshot(self) -> dict:
        try:
            return self.get_browser_settings() or {}
        except Exception:  # noqa: BLE001 - no browser has synced yet
            return {}

    # ---------- Read filters in the open browser ----------

    def set_read_filters(self, min_footprints: Optional[int] = None, min_fp_quality: Optional[int] = None,
                         show_duplicates: Optional[bool] = None, show_qc_fail: Optional[bool] = None,
                         all_reads: Optional[bool] = None, auto_relax: Optional[bool] = None) -> dict:
        """Set the browser's read filters, as the Reads toolbar does.

        Args:
            min_footprints: Min footprints per read; -1 is "All reads, including uncalled".
            min_fp_quality: Footprint-quality gate (0-255; 0 off).
            show_duplicates, show_qc_fail: The duplicate (0x400) and QC-fail (0x200) toggles.
            all_reads: True: "All reads, including uncalled" (min_footprints -1). False: back to a threshold
                (``min_footprints``, default 5, the browser's default).
            auto_relax: Min footprints' auto-relax (on by default): an untouched default that would hide every read
                of a dataset in view is lowered to 0, and the toolbar says so.

        With no browser tab, figures from the defaults use them too (:meth:`figure`). Pair with
        :meth:`set_read_policy` for this client's own read requests.
        """
        if all_reads is True:
            min_footprints = -1
        elif all_reads is False and (min_footprints is None or int(min_footprints) < 0):
            min_footprints = DEFAULT_MIN_FOOTPRINTS
        data: Dict[str, Any] = {}
        if min_footprints is not None:
            if int(min_footprints) < -1:
                raise ValueError("min_footprints must be -1 (all reads, including uncalled) or more")
            data["min_footprints"] = int(min_footprints)
        if min_fp_quality is not None:
            if not 0 <= int(min_fp_quality) <= 255:
                raise ValueError("min_fp_quality must be 0-255")
            data["min_fp_quality"] = int(min_fp_quality)
        if show_duplicates is not None:
            data["show_duplicate_reads"] = bool(show_duplicates)
        if show_qc_fail is not None:
            data["show_qc_fail_reads"] = bool(show_qc_fail)
        if auto_relax is not None:
            data["min_footprints_auto_relax"] = bool(auto_relax)
        if not data:
            raise ValueError("Give at least one read filter")
        return self._post("/api/jupyter/settings", data)

    def set_show_diagnostic_layers(self, show: bool = True) -> dict:
        """List diagnostic layers in the open browser's layer list ("Show diagnostic layers"; off by default).

        Diagnostic layers are intermediate layers kept for checking an analysis, such as the BAM's TF calls
        (``tf_bam_original``) next to the re-called ones (``tf_native_replay``). This only changes which layers the
        list shows: figures and sessions that name a diagnostic layer render it either way. It is a per-viewer
        setting, the same as the browser's switch at the foot of Advanced layers; the same key,
        ``show_diagnostic_layers``, works in :meth:`set_display_settings` and :meth:`apply_browser_settings`.
        """
        return self._post("/api/jupyter/settings", {"show_diagnostic_layers": bool(show)})

    MINIMIZED_BAR_POSITIONS: Tuple[str, ...] = ("below-datasets", "above-datasets")

    def set_minimized_bar_position(self, position: str = "below-datasets") -> dict:
        """Where the open browser's minimized-panels bar sits: ``'below-datasets'`` (the default: directly below the
        dataset panels, above the analysis panels) or ``'above-datasets'`` (between the main controls and the datasets).

        The bar lists minimized dataset panels (click restores, drag onto the panels restores there, right-click for
        Restore / Close / Restore all) and shows only while a panel is minimized. A per-viewer setting, the same as
        Settings > Reads & Display > Minimized panels; ``get_browser_settings()["minimized_bar_position"]`` reads it
        back, and the same key works in :meth:`set_browser_settings` and :meth:`apply_browser_settings`. Figures draw
        no bar (minimized panels are left out of them, as in the browser's exports).
        """
        value = str(position).strip().lower().replace("_", "-").replace(" ", "-")
        aliases = {"below": "below-datasets", "above": "above-datasets", "top": "above-datasets", "default": "below-datasets"}
        value = aliases.get(value, value)
        if value not in self.MINIMIZED_BAR_POSITIONS:
            raise ValueError(f"position must be one of {', '.join(self.MINIMIZED_BAR_POSITIONS)}: {position!r}")
        return self._post("/api/jupyter/settings", {"minimized_bar_position": value})

    def get_read_filters(self) -> dict:
        """The open browser's read filters: ``min_footprints`` (-1: all reads, including uncalled),
        ``min_fp_quality``, ``show_duplicate_reads``, ``show_qc_fail_reads`` (None: no browser has synced).

        Min footprints as the toolbar's Filter group shows it (3.2): ``default_min_footprints`` (5),
        ``min_footprints_is_default``, ``min_footprints_auto_relax``, ``min_footprints_relaxed`` (auto-relax lowered
        the default to 0: ``{"from", "label", "hidden"}``, else None), ``reads_hidden_by_min_footprints`` (over the
        read panels in view: ``reads``, ``hidden``, ``uncalled_hidden``, ``few_footprints_hidden``, ``datasets``;
        as of the tab's last settings sync, None until counted; :meth:`get_hidden_reads` counts now) and ``summary``, one plain sentence. With no browser synced, ``min_footprints`` is None
        and the summary describes the default, which figures drawn with no tab use. :meth:`get_hidden_reads` counts
        any region from Python.
        """
        s = self._settings_snapshot()
        out = {k: s.get(k) for k in ("min_footprints", "min_fp_quality", "show_duplicate_reads", "show_qc_fail_reads")}
        value = out["min_footprints"]
        effective = DEFAULT_MIN_FOOTPRINTS if value is None else int(value)
        out.update(
            default_min_footprints=DEFAULT_MIN_FOOTPRINTS,
            min_footprints_is_default=effective == DEFAULT_MIN_FOOTPRINTS,
            min_footprints_auto_relax=s.get("min_footprints_auto_relax"),
            min_footprints_relaxed=s.get("min_footprints_relaxed"),
            reads_hidden_by_min_footprints=s.get("reads_hidden_by_min_footprints"),
            summary=min_footprints_sentence(effective)
            + (" (Auto-relaxed from the default.)" if s.get("min_footprints_relaxed") and effective == 0 else ""),
        )
        return out

    def get_hidden_reads(self, chrom: Optional[str] = None, start: Optional[int] = None, end: Optional[int] = None,
                         dataset_ids: Optional[Sequence[str]] = None, min_footprints: Optional[int] = None,
                         include_duplicates: Optional[bool] = None, include_qcfail: Optional[bool] = None,
                         spanning: Optional[bool] = None) -> dict:
        """What Min footprints hides in a region: the count beside the toolbar's control ("Min footprints 5
        (default) · 29 of 3,202 hidden"), per dataset and in all.

        Args:
            chrom, start, end: The region (default: the browser's view).
            dataset_ids: Datasets to count (default: every loaded dataset).
            min_footprints: The threshold (-1: all reads, including uncalled). Default: the open browser's
                setting, else the browser's default (5); ``min_footprints_source`` says which.
            include_duplicates, include_qcfail, spanning: The read track's other filters (default: the open
                browser's duplicate and QC-fail toggles and Span, as its count uses; with no browser, off).

        Returns:
            ``min_footprints``, ``default_min_footprints`` (5), ``is_default``, ``hides_uncalled``, ``reads`` (the
            reads the filter applies to), ``hidden_reads`` = ``uncalled_hidden`` + ``few_footprints_hidden``,
            ``datasets`` (the same per dataset; ``counted: False`` where the data type has no per-read counts),
            ``summary`` (one sentence).
        """
        if chrom is None:
            region = self.get_region()
            chrom, start, end = region['chrom'], region['start'], region['end']
        params: Dict[str, Any] = {'chrom': chrom, 'start': int(start), 'end': int(end)}
        for key, value in (('include_duplicates', include_duplicates), ('include_qcfail', include_qcfail),
                           ('spanning', spanning)):
            if value is not None:
                params[key] = str(bool(value)).lower()
        if dataset_ids:
            params['dataset_ids'] = ",".join(dataset_ids)
        if min_footprints is not None:
            if int(min_footprints) < -1:
                raise ValueError("min_footprints must be -1 (all reads, including uncalled) or more")
            params['min_footprints'] = int(min_footprints)
        result = self._get("/api/reads/min_footprints_hidden", params=params)
        if isinstance(result, dict) and "min_footprints" in result:
            hidden, reads = result.get("hidden_reads", 0), result.get("reads", 0)
            result["summary"] = (min_footprints_sentence(result["min_footprints"])
                                 + f" In view: {hidden:,} of {reads:,} reads hidden.")
        return result

    def set_reverse_view(self, reversed: bool = True) -> dict:
        """Reverse the view (the browser's Reverse; "Flip to gene direction" turns it on for a minus-strand
        gene, so reads and metaprofiles flip together). Figures drawn with no tab follow it too."""
        return self._post("/api/jupyter/settings", {"reversed": bool(reversed)})

    # ---------- Layer colours ----------

    def set_layer_colors(self, colors: Optional[Dict[str, Optional[str]]] = None, replace: bool = False,
                         **layer_colors: Optional[str]) -> dict:
        """Set the session's layer colours (Labels → Layer colours), as ``#rrggbb``.

        They win over the saved defaults (:meth:`set_default_layer_colors`), which win over the built-in colours.
        ``None`` for a layer resets it; ``replace=True`` drops the session's other colours. Aliases share a colour
        (msp = fire, mod = m6a, footprint = nuc). Saved with the session; figures follow them (with no browser tab
        too), and the default metaprofile's sources that follow a layer take its colour.

        Example::

            b.set_layer_colors(nuc="#4b5563", tf="#dc2626")
            b.set_layer_colors({"fire": None})       # back to the default
        """
        merged = {**(colors or {}), **layer_colors}
        if not merged and not replace:
            raise ValueError("Give layer colours (layer='#rrggbb'), or replace=True to clear them")
        data: Dict[str, Any] = {"layer_color_overrides": merged}
        if replace:
            data["replace_layer_color_overrides"] = True
        return self._post("/api/jupyter/settings", data)

    def reset_layer_colors(self, layers: Optional[Union[str, Sequence[str]]] = None,
                           include_saved_defaults: bool = False) -> dict:
        """Reset layer colours: the named layers (default: every layer) lose the session's colour; with
        ``include_saved_defaults`` their saved defaults go too, so the built-in colours show."""
        names = self._list_param(layers)
        if names is None:
            result = self.set_layer_colors(replace=True)
        else:
            result = self.set_layer_colors({name: None for name in names})
        if include_saved_defaults:
            if names is None:
                names = list(self.get_default_layer_colors())
            if names:
                self.set_default_layer_colors({name: None for name in names})
        return result

    def get_default_layer_colors(self) -> dict:
        """The saved default layer colours on this computer (``layer_colors`` in the analysis preferences)."""
        return dict(self._get("/api/preferences/analysis").get("layer_colors") or {})

    def set_default_layer_colors(self, colors: Optional[Dict[str, Optional[str]]] = None,
                                 **layer_colors: Optional[str]) -> dict:
        """Save default layer colours on this computer ("Save as my default colours"; ``None`` forgets one).

        New sessions start with them, and every figure uses them under the session's own colours. Refused on a
        public server and in a tour tab. The open browser takes them at once. Returns the saved defaults.
        """
        merged = {**(colors or {}), **layer_colors}
        if not merged:
            raise ValueError("Give layer colours to save (layer='#rrggbb', or None to forget one)")
        r = self._http_session().put(f"{self.url}/api/preferences/analysis", json={"layer_colors": merged}, timeout=30)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except Exception:  # noqa: BLE001
                detail = r.text[:200]
            raise RuntimeError(detail or f"Could not save the default layer colours ({r.status_code})")
        saved = dict((r.json() or {}).get("layer_colors") or {})
        try:
            self._post("/api/jupyter/settings", {"user_layer_colors": merged})
        except Exception:  # noqa: BLE001 - the preferences file is what counts; a tab reads it on load
            pass
        return saved

    def save_layer_colors_as_default(self) -> dict:
        """The colours the open browser shows now (saved defaults with the session's over them) become the
        saved defaults, as "Save as my default colours"."""
        colors = self.get_layer_colors()
        return self.set_default_layer_colors(colors["effective"]) if colors["effective"] else {}

    def get_layer_colors(self) -> dict:
        """Layer colours: ``session`` (the open browser's session colours), ``saved_defaults`` (this computer's)
        and ``effective`` (session over saved defaults; a layer in neither has its built-in colour)."""
        session = dict(self._settings_snapshot().get("layer_color_overrides") or {})
        try:
            saved = self.get_default_layer_colors()
        except Exception:  # noqa: BLE001 - a public server keeps no preferences
            saved = dict(self._settings_snapshot().get("user_layer_colors") or {})
        return {"session": session, "saved_defaults": saved, "effective": {**saved, **session}}

    # ---------- Quantify a window ----------

    QUANT_ANCHORS = ("tss", "gene-end", "centre", "position", "site")

    def set_window_quant(self, window: Any = ..., spec: Optional[dict] = None, axis: Optional[dict] = None,
                         open_in: Any = ...) -> dict:
        """Set Quantify a window in the open browser (the metaprofiles' window, measures and axis).

        Args:
            window: ``{"chrom", "from", "to", "relative"}`` (bp; ``relative``: from/to are distances from the
                axis anchor), or None to clear it. Left out: unchanged.
            spec: Fields of the quantification to change: ``measures`` (ids; empty: the active layers),
                ``bounds`` (window | region | sites | hits: the selected hits, with ``hit_union`` and ``hit_cap``),
                ``comparison`` (clusters | datasets | clusters-datasets | pools | selection, with ``selection_group_by``), ``value`` (raw | enrichment), ``baseline``, ``stat`` (mean | area), ``compare``
                (off | diff | log2ratio), ``ci``, ``resamples``, ``seed``, ``min_reads``, ``read_cap``,
                ``layer_units`` (curve | exact), ``read_source`` (panel | fetch), ``size_from`` / ``size_to``, ...
                snake_case or the browser's camelCase.
            axis: ``mode`` (genome | relative), ``anchor`` (tss | gene-end | centre | position | site), ``gene``
                (an id; None: the gene nearest the view centre), ``position`` (bp).
            open_in: Open the Quantify window panel (``"track"``) or show the card in the cluster profiles
                (``"cluster"``); None closes it. Left out: unchanged.

        Quantify charts are drawn in the browser; figures leave the window band out, as browser exports do.
        """
        wq: Dict[str, Any] = {}
        if window is not ...:
            wq["window"] = window
        if spec:
            wq["spec"] = self._camel_keys(spec)
        if axis:
            ax = dict(axis)
            if ax.get("anchor") is not None and ax["anchor"] not in self.QUANT_ANCHORS:
                raise ValueError(f"anchor must be one of {', '.join(self.QUANT_ANCHORS)}")
            wq["axis"] = ax
        if open_in is not ...:
            if open_in not in ("track", "cluster", None):
                raise ValueError("open_in must be 'track', 'cluster' or None")
            wq["open_in"] = open_in
        if not wq:
            raise ValueError("Give a window, spec, axis or open_in")
        return self._post("/api/jupyter/settings", {"window_quant": wq})

    def set_quant_window(self, chrom: str = None, start: int = None, end: int = None,
                         relative: bool = False) -> dict:
        """The quantification window: genomic ``start``-``end`` on ``chrom`` (default: the view's chromosome), or
        with ``relative=True`` distances from the axis anchor. No arguments clear it."""
        if start is None and end is None:
            return self.set_window_quant(window=None)
        if start is None or end is None or int(end) <= int(start):
            raise ValueError("Give start < end")
        if chrom is None:
            chrom = (self.get_region() or {}).get("chrom")
        return self.set_window_quant(window={"chrom": chrom, "from": int(start), "to": int(end), "relative": bool(relative)})

    def set_quant_spec(self, **spec) -> dict:
        """Change the quantification's measures, bounds, comparison and statistics (see :meth:`set_window_quant`).

        ``comparison`` is ``clusters``, ``datasets``, ``clusters-datasets``, ``pools`` or ``selection`` (Quantify by
        selection: groups are the combinations of the selected classes; ``selection_group_by`` lists the class
        keys or short names to group by, default the first selected class, carriers against non-carriers; ``["*"]``:
        every combination), computed by the hub's Quantify tab (:meth:`quantify` computes the same table here). A
        browser before 3.2 falls back to its default comparison (clusters), as it does for any comparison it doesn't
        know.

        ``bounds`` is ``window``, ``region``, ``sites`` (meta-locus) or ``hits``: the selected hits (the one selection's
        features with a span, read when the card computes), each read-hit pair one unit; ``hit_union=True`` counts each
        read once over the hits it covers, ``hit_cap`` limits the hits (default 200). :meth:`quantify` with ``hits=``
        computes the same table here."""
        comparison = spec.get("comparison")
        if comparison is not None and comparison not in self.QUANT_COMPARISONS:
            raise ValueError(f"comparison must be one of {', '.join(self.QUANT_COMPARISONS)}")
        bounds = spec.get("bounds")
        if bounds is not None and bounds not in self.QUANT_BOUNDS:
            raise ValueError(f"bounds must be one of {', '.join(self.QUANT_BOUNDS)}")
        for key in ("selection_group_by", "selectionGroupBy"):
            if key in spec and spec[key] is not None:
                value = spec[key]
                spec[key] = [value] if isinstance(value, str) else [str(v) for v in value]
        return self.set_window_quant(spec=spec)

    def set_metaprofile_axis(self, mode: str = "relative", anchor: str = "tss", gene: str = None,
                             position: int = None, ruler: Optional[bool] = None,
                             ruler_height: Optional[int] = None) -> dict:
        """The metaprofiles' x-axis: genome coordinates (``mode="genome"``) or relative to an anchor (a gene's
        TSS or end, the view centre, a position, or the meta-locus site). Relative numbers are signed by the
        anchor's direction; :meth:`set_reverse_view` flips reads and plots together.

        ``ruler``: on a relative axis, draw the relative x-axis under each metaprofile in the main view (and in
        figures) in its own band of ``ruler_height`` px (14-48, default 20); the row grows by the band.
        Left out: unchanged (on by default). The Quantify window panel has the same switches."""
        if mode not in ("genome", "relative"):
            raise ValueError("mode must be 'genome' or 'relative'")
        axis = {"mode": mode, "anchor": anchor, "gene": gene, "position": int(position) if position is not None else None}
        if ruler is not None:
            axis["ruler"] = bool(ruler)
        if ruler_height is not None:
            h = int(ruler_height)
            if not 14 <= h <= 48:
                raise ValueError("ruler_height must be between 14 and 48 px")
            axis["rulerHeight"] = h
        return self.set_window_quant(axis=axis)

    def open_quantify(self, where: Optional[str] = "track") -> dict:
        """Open the Quantify window panel (``"track"``) or show the Quantify card in the cluster profiles
        (``"cluster"``); None closes it."""
        return self.set_window_quant(open_in=where)

    def get_window_quant(self) -> dict:
        """The open browser's Quantify a window state: ``window``, ``spec``, ``axis`` and ``openIn``."""
        return dict(self._settings_snapshot().get("window_quant") or {})

    # ---------- Plots ----------

    def set_workspace(self, view: str = "browser") -> dict:
        """Which workspace covers the reads: ``"browser"``, ``"plots"`` or ``"hub"`` (the feature hub).

        The hub workspace is on in 3.2. Only when that browser has turned it off (the 3.2.x escape hatch:
        ``?hub_workspace=0`` or Settings › Read Display › Feature hub workspace) does ``"hub"`` leave the browser
        showing, with a message there. ``get_plots_state()["workspace"]`` says what is shown."""
        if view not in WORKSPACES:
            raise ValueError(f"workspace must be one of {', '.join(WORKSPACES)}")
        return self._post("/api/jupyter/settings", {"workspace": view})

    def open_plot(self, spec: Optional[dict] = None, **fields) -> dict:
        """Open Plots with a new plot in the builder, as the Plots toolbar does.

        ``spec`` is a PlotSpec as Plots saves it (a Gallery entry's ``plot``, a session's
        ``plotsWorkspace.current``); ``fields`` override it (snake_case or camelCase): ``type`` (metaprofile,
        heatmap, size-enrichment, v-plot, histogram, co-accessibility, ...; differential opens the hub's Compare › Differential, with a ``note``), ``source`` or
        ``sources`` (several layers in one plot), ``where`` (view | bed | features | random), ``group_by``
        (dataset | cluster | ...), ``compare``, ``summary``, ``sampling``, ``axis`` and each type's settings.
        Fields left out take the browser's defaults (the browser normalises the spec, so an unknown value
        falls back rather than failing).

        Plots are drawn by the browser: figures (:meth:`figure`, either engine) draw the read view, not Plots.
        Use :meth:`keep_plot` to keep the result in the Gallery and Save in Plots to export it.
        """
        plot = {**(spec or {}), **self._camel_keys(fields)}
        reply = self._post("/api/jupyter/settings", {"plot": plot})
        if plot.get("type") == "differential":
            # 3.2: Differential features left the Plots builder for the Feature hub (Compare › Differential).
            reply = {**(reply if isinstance(reply, dict) else {}), "note": self.DIFFERENTIAL_MOVED_NOTE}
        return reply

    DIFFERENTIAL_MOVED_NOTE = (
        "Differential features is in the Feature hub since 3.2 (Compare › Differential): the browser opened that tab with "
        "these settings (with the hub workspace off it keeps them and says how to turn the hub on). run_differential(a, b, "
        "features=...) computes the same table here.")

    def close_plots(self) -> dict:
        """Back to the browser from Plots or the hub."""
        return self.set_workspace("browser")

    def keep_plot(self, name: str = None) -> dict:
        """Keep the Plots builder's plot in the Gallery (Keep; the plot must have been drawn)."""
        action = {"type": "plots_keep"}
        if name:
            action["name"] = str(name)
        return self.queue_browser_actions([action], label="Python: keep plot")

    def get_plots_state(self) -> dict:
        """Plots in the open browser: ``workspace`` (which one covers the reads), ``builder`` (the plot being
        edited and the BED sets loaded) and ``gallery`` (each card's id, name, status: working or kept)."""
        s = self._settings_snapshot()
        return {"workspace": s.get("workspace"), "builder": dict(s.get("plots_workspace") or {}),
                "gallery": list(s.get("plots_gallery") or [])}

    def get_plot_spec(self) -> dict:
        """The PlotSpec in the Plots builder (``open_plot(spec)`` reopens it)."""
        return dict((self.get_plots_state()["builder"] or {}).get("current") or {})

    def load_bed_regions(self, path: str) -> dict:
        """Read a BED file as Plots does for Where = BED region sets: its regions (chrom, start, end, name,
        strand), skipped lines and name. The server reads the path (a lab server: inside its data roots)."""
        return self._post("/api/plots/bed_regions", {"path": str(path)})

    # ---------- Feature hub ----------

    #: Hit-list filters of the hub's All feature sets tab (snake_case here, as the browser sends them in camelCase).
    HUB_FILTER_KEYS = frozenset({"type_filter", "min_prevalence", "min_strength", "max_q", "score_filters",
                                 "hidden_sets", "shared_only", "compare"})
    _HUB_TAB_RE = re.compile(r"^[a-z][a-z0-9-]{0,47}$")

    @staticmethod
    def _hub_tab_id(tab: str) -> str:
        t = str(tab or "").strip().lower()
        t = {"hits": "sets"}.get(t, t)  # 3.1.1's Hits tab is All feature sets
        if t != "overview" and not BrowserClient._HUB_TAB_RE.match(t):
            raise ValueError(f"not a hub tab id: {tab!r} (get_hub_state()['tabs'] lists them)")
        return t

    def set_hub_tab(self, tab: str) -> dict:
        """Show a tab of the open browser's Feature hub: ``"overview"``, ``"sets"`` (All feature sets; 3.1.1's
        ``"hits"``), ``"combos"``, ``"assoc"``, ``"differential"``, ``"quantify"``, ``"overlay"``, or any tab a later build or pack registers
        (``get_hub_state()["tabs"]``). The tab is kept with the session. An id the browser doesn't know shows the
        Overview (hub workspace on) or the hit list (off), as a session with that id does."""
        return self._post("/api/jupyter/settings", {"hub_tab": self._hub_tab_id(tab)})

    def get_hub_state(self) -> dict:
        """The open browser's Feature hub: ``tab`` (as stored in the session), ``active`` (the tab shown),
        ``workspace_flag`` (the 3.2 hub shell is on), ``full_window``, ``on_meta_locus``, ``tabs`` (each registered
        tab's id, section, label and ``meta_locus``: ``"ok"`` or the reason it is disabled there), ``selected_hits``,
        ``selected_classes``, ``selection`` (as :meth:`get_feature_selection` returns it) and ``sets`` (the feature sets it lists: id, type, label, hits on the page, producer)."""
        return dict(self._settings_snapshot().get("hub") or {})

    def get_feature_sets(self) -> List[dict]:
        """Every feature set the hub can list: the open scans' sets (from the server, ``source: "scan"``) and the
        browser's own sets in view (Find classes runs, NFR runs, SVs, peaks, Differences; ``source: "browser"``,
        as the open tab last reported them). Each: ``set_id``, ``type_id``, ``label``, ``source``, ``scan_id``,
        ``count`` (hits in the set, when known)."""
        out: List[dict] = []
        seen = set()
        for scan in (self._get("/api/scan/list") or {}).get("scans") or []:
            for info in scan.get("sets") or []:
                sid = info.get("setId")
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                t = info.get("type") or {}
                out.append({"set_id": sid, "type_id": info.get("typeId") or t.get("typeId"),
                            "label": t.get("plural") or t.get("label") or sid, "source": "scan",
                            "scan_id": scan.get("scanId"), "scan_label": scan.get("label"), "count": info.get("count")})
        for info in self.get_hub_state().get("sets") or []:
            sid = info.get("set_id")
            if not sid or sid in seen or info.get("producer") != "browser":
                continue
            seen.add(sid)
            out.append({"set_id": sid, "type_id": info.get("type_id"), "label": info.get("label") or sid,
                        "source": "browser", "scan_id": None, "count": info.get("count")})
        return out

    def query_hits(self, scope: Union[str, dict, Sequence[Any]] = "view", filters: Optional[dict] = None,
                   sort: Union[str, dict, None] = None, offset: int = 0, limit: int = 100,
                   providers: Optional[List[dict]] = None) -> dict:
        """One page of hits, as the hub's All feature sets tab asks for it (``/api/hub/hits/query``).

        ``scope``: ``"view"`` (the browser's current view), ``"genome"`` or ``"scan"`` (the scan files),
        ``(chrom, start, end)``, or a scope dict as the hub sends it (``{"kind": "bed", "bed": path}``,
        ``{"kind": "genes", "genes": [...]}``, ``{"kind": "regions", "regions": [[chrom, start, end], ...]}``,
        ``{"kind": "anchors", "anchors": [[chrom, pos], ...]}``). ``filters`` (snake_case or camelCase):
        ``type_filter``, ``min_prevalence``, ``min_strength``, ``max_q``, ``score_filters`` (``[{"name", "op",
        "value"}]``), ``hidden_sets``, ``shared_only``, ``compare`` (two column keys for Δ). ``sort``: ``"locus"``,
        ``"prevalence"``, ``"strength"``, ``"q"``, ``"label"``, ``"delta"``, or ``{"key", "dir"}``. Scan sets are
        indexed on the server; the browser's own sets (Find classes, NFRs, peaks) live in the tab, so pass them as
        ``providers`` (FeatureSet dicts) to include them. Returns ``rows`` (``source``, ``setId``, ``hit``),
        ``total``, ``offset``, ``limit`` and ``hasMore``."""
        if isinstance(scope, str):
            kind = scope.strip().lower()
            if kind == "view":
                r = self.get_region()
                scope = {"kind": "view", "chrom": r["chrom"], "start": int(r["start"]), "end": int(r["end"])}
            elif kind in ("genome", "scan"):
                scope = {"kind": kind}
            else:
                raise ValueError("scope must be 'view', 'genome', 'scan', (chrom, start, end) or a scope dict")
        elif isinstance(scope, (list, tuple)):
            if len(scope) != 3:
                raise ValueError("a region scope is (chrom, start, end)")
            scope = {"kind": "view", "chrom": str(scope[0]), "start": int(scope[1]), "end": int(scope[2])}
        elif not isinstance(scope, dict):
            raise ValueError("scope must be 'view', 'genome', 'scan', (chrom, start, end) or a scope dict")
        f = dict(filters or {})
        unknown = [k for k in f if k not in self.HUB_FILTER_KEYS and k not in self._camel_keys(dict.fromkeys(self.HUB_FILTER_KEYS))]
        if unknown:
            raise ValueError(f"unknown hub filters: {', '.join(map(str, unknown))} (one of {', '.join(sorted(self.HUB_FILTER_KEYS))})")
        if isinstance(sort, str):
            sort = {"key": sort, "dir": "desc" if sort in ("prevalence", "strength", "delta") else "asc"}
        body = {"scope": scope, "providers": list(providers or []), "hiddenSets": [], "typeFilter": "", "minPrevalence": None,
                "sort": sort or {"key": "locus", "dir": "asc"}, "compare": None, **self._camel_keys(f),
                "offset": max(0, int(offset)), "limit": max(1, min(500, int(limit)))}
        return self._post("/api/hub/hits/query", body)

    def run_overlay(self, loci: Sequence[dict], observations: Optional[List[dict]] = None, layer: str = "regular",
                    align: str = "left", flank: int = 1000, bin_bp: Optional[int] = None, pile_max: int = 400,
                    seed: Optional[str] = None, include_duplicates: Optional[bool] = None,
                    include_qcfail: Optional[bool] = None, min_footprints: Optional[int] = None,
                    hide_uncalled: Optional[bool] = None, min_fp_quality: Optional[int] = None) -> dict:
        """The hub's Overlay (``/api/hub/overlay``): the loci's patches aligned and pooled, per observation, with
        denominators (molecules measured at each position) and a pile sample.

        ``loci``: dicts with ``chrom``, ``start``, ``end``, ``anchor`` (and ``strand``, ``label``), e.g. the rows of
        :meth:`query_hits` (their ``hit``). ``observations``: as the browser sends them; by default each open
        dataset at the current view (``obsId`` = dataset id). ``layer``: ``regular``, ``disordered``,
        ``undetermined``, ``low_information``, ``undersized``, ``missing``, ``nucleosome``, ``tf`` or
        ``"layer:<name>"``; ``align``: ``anchor``, ``left``, ``right`` or ``scaled``.

        Read filters, as the browser's Overlay sends them (each None: the client's read policy, :meth:`set_read_policy`,
        else the browser's defaults): ``include_duplicates`` / ``include_qcfail`` (the toolbar's toggles),
        ``min_footprints`` (-1: all reads, including uncalled; it decides the uncalled rule), ``hide_uncalled``,
        ``min_fp_quality``."""
        locs = [dict(l) for l in loci or [] if isinstance(l, dict)]
        if not locs:
            raise ValueError("run_overlay needs loci (dicts with chrom, start, end, anchor)")
        if observations is None:
            r = self.get_region()
            observations = [{"obsId": d["id"], "datasetId": d["id"], "label": d.get("label") or d["id"], "kind": "linear",
                             "chrom": r["chrom"], "start": int(r["start"]), "end": int(r["end"])}
                            for d in self.get_datasets() if d.get("id")]
        policy = self._read_policy_values(include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                                          hide_uncalled=hide_uncalled, min_fp_quality=min_fp_quality)
        body = {"loci": locs, "observations": list(observations), "layer": layer, "align": align, "flank": int(flank),
                "pileMax": int(pile_max), "includeDuplicates": bool(policy.get("include_duplicates", False)),
                "includeQcFail": bool(policy.get("include_qcfail", False))}
        if bin_bp is not None:
            body["binBp"] = int(bin_bp)
        if seed is not None:
            body["seed"] = str(seed)
        # The read policy rides on the URL as every hub request's does (_hub_request); this call's values win, and
        # the body's duplicate / QC-fail flags say the same.
        params = self._explicit_read_params(min_footprints=min_footprints, hide_uncalled=hide_uncalled,
                                            min_fp_quality=min_fp_quality, include_duplicates=body["includeDuplicates"],
                                            include_qcfail=body["includeQcFail"])
        return self._hub_request("post", "/api/hub/overlay", body, params=params or None)

    # ---------- Meta-locus (Preview) ----------

    def start_meta_locus_pool(self, bed_path: str = None, regions: Sequence[Sequence[Any]] = None,
                              name: str = None, dataset_ids: Optional[Union[str, Sequence[str]]] = None,
                              anchor: str = "centre", flank_bp: int = 10_000, wait: bool = False,
                              timeout: float = 600, poll_interval: float = 1.0, **pool_rules) -> dict:
        """Pool a BED file's sites into one virtual locus (the meta-locus): reads of each site, minus-strand sites
        flipped, built in the background. A pool of the same spec is reused.

        Args:
            bed_path: A BED file the server can read; or ``regions`` as ``[[chrom, start, end, strand, name], ...]``.
            anchor: Where each site is centred: ``"centre"``, ``"start"`` or ``"end"`` (strand-aware).
            flank_bp: Bases each side of the anchor.
            dataset_ids: Datasets to pool (default: every dataset).
            wait: Poll until the pool is ready (or fails), up to ``timeout`` seconds.
            **pool_rules: Other pool rules (``policy``, ``min_overlap_bp``, ``max_entries``, ``workers``, ...).

        Returns the pool's status (``pool_id``, ``status``, ``progress``). Not on a public server.
        """
        body: Dict[str, Any] = {"anchor": anchor, "flank_bp": int(flank_bp), **pool_rules}
        if bed_path:
            body["bed_path"] = str(bed_path)
        elif regions:
            body["regions"] = [list(r) for r in regions]
        else:
            raise ValueError("Give bed_path or regions")
        if name:
            body["name"] = name
        ids = self._list_param(dataset_ids)
        if ids:
            body["dataset_ids"] = ids
        status = self._post("/api/meta_locus/pools", body)
        if wait:
            status = self.wait_meta_locus_pool(status["pool_id"], timeout=timeout, poll_interval=poll_interval)
        return status

    def wait_meta_locus_pool(self, pool_id: str, timeout: float = 600, poll_interval: float = 1.0) -> dict:
        """Poll a pool until it is ready, failed or cancelled; raises TimeoutError after ``timeout`` seconds."""
        import time
        deadline = time.monotonic() + float(timeout)
        while True:
            status = self.get_meta_locus_pool(pool_id)
            if status.get("status") not in ("building", "queued", "pending"):
                return status
            if time.monotonic() > deadline:
                raise TimeoutError(f"Meta-locus pool {pool_id} still building after {timeout} s")
            time.sleep(float(poll_interval))

    def probe_meta_locus_pool(self, bed_path: str = None, regions: Sequence[Sequence[Any]] = None,
                              anchor: str = "centre", flank_bp: int = 10_000, **pool_rules) -> dict:
        """Is the pool of this spec built already (``cached``: opens at once)?"""
        body: Dict[str, Any] = {"anchor": anchor, "flank_bp": int(flank_bp), **pool_rules}
        if bed_path:
            body["bed_path"] = str(bed_path)
        if regions:
            body["regions"] = [list(r) for r in regions]
        return self._post("/api/meta_locus/pools/probe", body)

    def list_meta_locus_pools(self) -> List[dict]:
        """The server's meta-locus pools (status of each)."""
        return list(self._get("/api/meta_locus/pools").get("pools") or [])

    def get_meta_locus_pool(self, pool_id: str) -> dict:
        """A pool's status and progress (sites, entries done, fraction, ETA; per dataset)."""
        return self._get(f"/api/meta_locus/pools/{pool_id}")

    def cancel_meta_locus_pool(self, pool_id: str) -> dict:
        """Ask a building pool to stop."""
        return self._post(f"/api/meta_locus/pools/{pool_id}/cancel", {})

    def delete_meta_locus_pool(self, pool_id: str) -> dict:
        """Drop a pool from the server."""
        return self._delete(f"/api/meta_locus/pools/{pool_id}")

    META_LOCUS_READ_FILTERS = frozenset({
        "include_duplicates", "min_footprints", "min_fp_quality", "hide_terminal_gaps", "terminal_gap_threshold",
        "include_methylation", "include_layers", "requested_layers", "include_layer_qualities", "count_unit",
    })

    def get_meta_locus_reads(self, pool_id: str, seed: int = 1, count: int = 2000,
                             cursor: Optional[Dict[str, int]] = None, **filters) -> dict:
        """A seeded working set of the pool's reads (the browser's working set), More reads (pass the previous
        answer's ``cursor``) or a Resample (another ``seed``). Reads are in window coordinates with their site in
        ``meta``. ``filters`` are the pool's read filters: ``include_duplicates``, ``min_footprints``,
        ``min_fp_quality``, ``hide_terminal_gaps``, ``terminal_gap_threshold``, ``include_methylation``,
        ``include_layers``. QC-fail reads are not part of a pool's working set."""
        unknown = sorted(set(filters) - self.META_LOCUS_READ_FILTERS)
        if unknown:
            raise ValueError("Not a meta-locus read filter: " + ", ".join(unknown)
                             + " (supported: " + ", ".join(sorted(self.META_LOCUS_READ_FILTERS)) + ")")
        body: Dict[str, Any] = {"seed": int(seed), "count": int(count), **filters}
        if cursor:
            body["cursor"] = dict(cursor)
        return self._post_response(f"/api/meta_locus/pools/{pool_id}/reads", data=body, timeout=600).json()

    def get_meta_locus_view(self, pool_id: str) -> dict:
        """What the pool's virtual contig shows (seed, count, added reads)."""
        return self._get(f"/api/meta_locus/pools/{pool_id}/view")

    def set_meta_locus_view(self, pool_id: str, seed: int = None, count: int = None, more: int = None,
                            resample: bool = False, clear_extra: bool = False) -> dict:
        """Change what the virtual contig shows: a working set of ``count`` reads at ``seed``, ``more`` reads,
        a resample, or without the reads Find more / refill added."""
        body: Dict[str, Any] = {}
        for key, value in (("seed", seed), ("count", count), ("more", more)):
            if value is not None:
                body[key] = int(value)
        if resample:
            body["resample"] = True
        if clear_extra:
            body["clear_extra"] = True
        return self._post(f"/api/meta_locus/pools/{pool_id}/view", body)

    def find_more_meta_locus(self, pool_id: str, read_ids_by_dataset: Dict[str, Sequence[str]], k: int = 200,
                             max_scan: int = None, peak_regions: Sequence[Sequence[int]] = None) -> dict:
        """Find more like these reads in the pool (matches and read-site observations scanned, Wilson 95%)."""
        body: Dict[str, Any] = {"read_ids": {d: list(ids) for d, ids in read_ids_by_dataset.items()}, "k": int(k)}
        if max_scan is not None:
            body["max_scan"] = int(max_scan)
        if peak_regions:
            body["peak_regions"] = [list(p) for p in peak_regions]
        return self._post_response(f"/api/meta_locus/pools/{pool_id}/find_more", data=body, timeout=600).json()

    def refill_meta_locus(self, pool_id: str, assignments: Dict[str, Dict[str, int]],
                          target_per_cluster: int = None, max_scan: int = None,
                          peak_regions: Sequence[Sequence[int]] = None) -> dict:
        """Keep the workspace full: top up each cluster from the pool (``assignments``: dataset -> read -> cluster)."""
        body: Dict[str, Any] = {"assignments": assignments}
        if target_per_cluster is not None:
            body["target_per_cluster"] = int(target_per_cluster)
        if max_scan is not None:
            body["max_scan"] = int(max_scan)
        if peak_regions:
            body["peak_regions"] = [list(p) for p in peak_regions]
        return self._post_response(f"/api/meta_locus/pools/{pool_id}/refill", data=body, timeout=600).json()

    def open_meta_locus(self, bed_path: str, anchor: str = "centre", flank_bp: int = 10_000,
                        dataset_ids: Optional[Union[str, Sequence[str]]] = None, count: int = None,
                        seed: int = None, name: str = None, enable_preview: bool = False,
                        navigate: bool = True) -> dict:
        """Open a BED as a meta-locus in the open browser (Open BED as meta-locus): the pool builds, the view
        moves to it and shows a seeded working set of ``count`` reads. The meta-locus is a Preview feature:
        ``enable_preview=True`` turns Preview features on (as Settings does) when they are off."""
        action: Dict[str, Any] = {"type": "open_meta_locus", "bed_path": str(bed_path), "anchor": anchor,
                                  "flank_bp": int(flank_bp), "navigate": bool(navigate)}
        ids = self._list_param(dataset_ids)
        if ids:
            action["dataset_ids"] = ids
        if count is not None:
            action["count"] = int(count)
        if seed is not None:
            action["seed"] = int(seed)
        if name:
            action["name"] = name
        if enable_preview:
            action["enable_preview"] = True
        return self.queue_browser_actions([action], label="Python: meta-locus")

    def _meta_locus_action(self, action_type: str, **fields) -> dict:
        action = {"type": action_type, **{k: v for k, v in fields.items() if v is not None}}
        return self.queue_browser_actions([action], label="Python: meta-locus")

    def meta_locus_more_reads(self, count: int = 1000) -> dict:
        """More reads on the open meta-locus (the next of the pool's sampling order)."""
        return self._meta_locus_action("meta_locus_more_reads", count=int(count))

    def meta_locus_resample(self, seed: int = None) -> dict:
        """Resample the open meta-locus (a new seed, default the next; same working-set size)."""
        return self._meta_locus_action("meta_locus_resample", seed=seed)

    def meta_locus_find_more(self, k: int = 200, read_ids_by_dataset: Dict[str, Sequence[str]] = None) -> dict:
        """Find more like this on the open meta-locus: the selected reads, or the given ones."""
        return self._meta_locus_action("meta_locus_find_more", k=int(k), read_ids_by_dataset=read_ids_by_dataset)

    def meta_locus_clear_extra(self) -> dict:
        """Take out the reads Find more / Keep workspace full added."""
        return self._meta_locus_action("meta_locus_clear_extra")

    def meta_locus_back(self) -> dict:
        """Back to the real locus from the meta-locus."""
        return self._meta_locus_action("meta_locus_back")

    def meta_locus_return(self) -> dict:
        """Back to the meta-locus from the real locus."""
        return self._meta_locus_action("meta_locus_return")

    def get_meta_locus_state(self) -> Optional[dict]:
        """The open browser's meta-locus (BED path, anchor, flank, seed, count, added reads, pool id), or None."""
        return self._settings_snapshot().get("meta_locus")

    # ---------- Meta-locus: headless numbers (no browser tab needed) ----------

    def _meta_numbers_body(self, pool, session, seed, count, load_session: bool = False) -> Dict[str, Any]:
        body: Dict[str, Any] = {'load_session': True} if (load_session and session is not None) else {}
        if session is not None:
            if not isinstance(session, dict):
                import os
                with open(os.path.expanduser(str(session)), encoding='utf-8') as handle:
                    session = json.load(handle)
            if pool is None and (seed is not None or count is not None):
                # The session's own pool with another working set: a copy of its meta-locus block with them.
                import copy
                saved = ((session.get('frontend') or {}).get('metaLocus')) if isinstance(session, dict) else None
                if not isinstance(saved, dict):
                    raise ValueError("seed / count need a pool, or a session saved on a meta-locus view")
                session = copy.deepcopy(session)
                if seed is not None:
                    session['frontend']['metaLocus']['seed'] = int(seed)
                if count is not None:
                    session['frontend']['metaLocus']['count'] = int(count)
            body['session'] = session
        if pool is not None:
            spec = {'pool_id': pool} if isinstance(pool, str) else dict(pool)
            if seed is not None:
                spec['seed'] = int(seed)
            if count is not None:
                spec['count'] = int(count)
            body['meta_locus'] = self._meta_locus_param(spec)
        elif session is None:
            raise ValueError("Give a pool (pool id or spec) or a session saved on a meta-locus view")
        return body

    def get_meta_locus_profile(self, pool: Union[str, dict, None] = None, seed: Optional[int] = None,
                               count: Optional[int] = None, channels: Optional[Union[str, Sequence[str]]] = None, *,
                               session: Union[str, dict, None] = None, bins: Optional[int] = None,
                               out_tsv: Optional[str] = None, out_json: Optional[str] = None,
                               load_session: bool = False) -> dict:
        """The metaprofile of a meta-locus per bin, channel and group: all reads, each dataset, each cluster.

        The curves the browser draws (the read track's 'touch' bins over the view's 500-bin grid, from each panel's
        profile pool), with each bin's position in bp from the anchor and the reads covering it.

        Args:
            pool: A pool id (``start_meta_locus_pool``) or a spec ``{"bed", "anchor", "flank_bp", "datasets"}``.
            seed, count: The working set (the browser's seed and size; default 1 and 2000).
            channels: Layers (``"nuc"``, ``"tf"``, ``"fire"``, ``"m6a"``, ...); default the active layers.
            session: A session saved on a meta-locus view (its pool, working set, clusters and settings), instead of
                or with ``pool``.
            out_tsv, out_json: Also write the table (group, channel, bin, rel_start, rel_end, value,
                reads_covering) or the whole answer here.
            load_session: Load the session's datasets first (replaces what an open browser shows), as
                ``figure(load_session=True)`` does.

        Returns ``{"channels", "bins", "bin_bp", "axis_zero", "groups": {group: {"n_reads", "coverage",
        "channels": {channel: [values]}}}, "tsv", "meta_locus"}``.
        """
        body = self._meta_numbers_body(pool, session, seed, count, load_session)
        if channels is not None:
            body['channels'] = [channels] if isinstance(channels, str) else list(channels)
        if bins is not None:
            body['bins'] = int(bins)
        reply = self._post_json_or_raise("/api/meta_locus/profile", body)
        if out_tsv:
            with open(out_tsv, 'w', encoding='utf-8') as handle:
                handle.write(reply['tsv'] + "\n")
        if out_json:
            with open(out_json, 'w', encoding='utf-8') as handle:
                json.dump(reply, handle, indent=1)
        return reply

    def quantify_window(self, bounds: Optional[dict] = None, measures: Optional[Sequence[str]] = None,
                        comparison: Optional[str] = None, seed: Optional[int] = None, *,
                        spec: Optional[dict] = None, out_tsv: Optional[str] = None, load_session: bool = False,
                        windows: Optional[Sequence[dict]] = None, hits: Optional[Sequence[Any]] = None,
                        min_footprints: Optional[int] = None, **spec_fields) -> dict:
        """Quantify a window headlessly: the table the browser's Quantify card gives, computed on the server with the
        card's own engine (its Python twin), the same Wilson and bootstrap intervals and the same seeds.

        Args:
            bounds: Where: ``{"meta_locus": <pool id or spec>, "window": [-200, 50]}`` (bp from the anchor; minus-
                strand sites are already flipped), or ``{"session": <path or dict>, ...}`` (a session's view and
                clusters), plus optional ``"seed"`` / ``"count"`` (the working set), ``"window_genomic"``
                ([start, end) on the view's contig), ``"region"``. No window: the whole view (as the card says).
            measures: ``["layer:nuc", "layer:tf", "layer:fire", "layer:m6a", "size:band", ...]``; default the
                active layers. Families, geometries and the regularity score are browser-side (refused).
            comparison: ``"clusters"`` (falls back to datasets when nothing is clustered, as the card does),
                ``"datasets"``, ``"clusters-datasets"`` or ``"pools"`` (meta-locus). Default: the session's saved
                Quantify comparison, else ``"clusters"``.
            seed: The sampling seed, which is also the bootstrap seed unless ``boot_seed`` is given.
            spec / spec_fields: Any other QuantSpec field (camelCase or snake_case): ``value`` ("raw" |
                "enrichment"), ``baseline``, ``form``, ``compare``, ``reference``, ``stat``, ``ci``,
                ``resamples``, ``boot_seed``, ``test``, ``adjust``, ``min_reads``, ``read_cap``,
                ``flank_fraction``, ``layer_units`` ("curve" | "exact"), ``read_source``, ``size_from``,
                ``size_to``, ``bounds`` ("window" | "region" | "sites").
            out_tsv: Also write the card's TSV (with header lines saying what was measured) here.
            load_session: Load the session's datasets first (replaces what an open browser shows).
            windows: Several named windows instead of one, "one for each feature": ``[{"name": "TATA",
                "window": [-40, -20], "stat": "mean"}, {"name": "pause", "window": [20, 80], "stat": "max",
                "measures": ["layer:tf"]}]``. Each takes ``window`` (bp from the anchor) or ``window_genomic``, an
                optional ``measures`` list (default every measure) and ``stat`` ("mean", "sum" = value × bp summed
                over the window, or "max" = the curve's peak, layers in curve units). The result has one entry per
                window × measure; the TSV starts with window, window_span and stat columns.
            hits: Quantify over these hits (``bounds="hits"``; see :meth:`quantify`).
            min_footprints: Min footprints, as the read track's control: reads with fewer footprint calls are left
                out, and reads without calls too unless -1 ("All reads, including uncalled"); 0 keeps every called
                read. Default: the session's setting, else 5 (the browser's default). The other read filters
                (spanning, duplicates, QC-fail, footprint quality) come from the session.

        Returns ``{"result": {cells, groups, measures, tests, ...}, "tsv", "header", "bounds", "comparison",
        "read_source", "sampled", "read_basis", "read_filters", "meta_locus"}``. ``read_basis`` is the card's
        line, e.g. "4,560 reads (Min footprints 5)".
        """
        bounds = dict(bounds or {})
        q = dict(spec or {})
        min_footprints = self._quant_min_footprints(q, self._quant_min_footprints(dict(spec_fields), min_footprints))
        q.update({k: v for k, v in spec_fields.items() if k not in ("min_footprints", "minFootprints")})
        if "graph" in bounds:
            # Quantify on graph bounds (3.2): a graph insertion's interior, site, junction or flanks.
            return self._quantify_graph(bounds, measures, comparison, seed, q, out_tsv, min_footprints)
        if "variant" in bounds:
            # 3.2.1 Variants › Compare: a native SV's or lift difference's carriers vs non-carriers (quantify_variant).
            return self._quantify_variant(bounds, measures, comparison, seed, q, out_tsv, min_footprints)
        if comparison == "selection" or q.get("comparison") == "selection":
            # A view's clusters are not the selection's groups: quantify(comparison='selection') computes it.
            raise NotImplementedError(self.QUANT_SELECTION_MESSAGE)
        if measures is not None:
            q['measures'] = [measures] if isinstance(measures, str) else list(measures)
        if comparison is not None:   # unset: the session's saved comparison stands (else the card's default)
            q.setdefault('comparison', comparison)
        if seed is not None:
            q['seed'] = int(seed)
        body = self._meta_numbers_body(bounds.pop('meta_locus', None), bounds.pop('session', None),
                                       bounds.pop('seed', None), bounds.pop('count', None), load_session)
        for key in ('window', 'window_genomic'):
            if bounds.get(key) is not None:
                body[key] = [int(bounds[key][0]), int(bounds[key][1])]
                bounds.pop(key)
        if bounds.get('region'):
            body['region'] = str(bounds.pop('region'))
        if bounds:
            raise ValueError("Unknown bounds field(s): " + ", ".join(sorted(bounds))
                             + " (use meta_locus, session, window, window_genomic, region, seed, count)")
        body['spec'] = q
        if windows:
            body['windows'] = [dict(w) for w in windows]
        if hits is not None:
            body['hits'] = self._quant_hits(hits)
        if min_footprints is not None:
            body['min_footprints'] = int(min_footprints)
        reply = self._post_json_or_raise("/api/meta_locus/quantify", body)
        if out_tsv:
            with open(out_tsv, 'w', encoding='utf-8') as handle:
                handle.write(reply['tsv'] + "\n")
        return reply

    # ---------- Graph carriers and Quantify on graph bounds (3.2 graph-panel interactions) ----------

    GRAPH_CARRIER_OPTIONS = ("part", "flank", "junction", "margin", "spanning", "opening_bp", "min_allele_fraction",
                             "native_window", "native_non_carriers", "native_partial_bp", "axis", "interior_bins", "flank_bins",
                             "size_from", "size_to")
    GRAPH_FIGURE_MESSAGE = (
        "Graph panels, and the carriers / graph Quantify charts drawn on them, are drawn by the browser, not by figure "
        "engines: export them from the open browser (a panel's figure export captures the graph canvas). Their numbers "
        "are in Python: graph_features(), carrier_status() and quantify_window(bounds={'graph': ...}) (its 'result', "
        "'tsv' and the 'profile' along the feature).")

    def _graph_post(self, path: str, body: dict, min_footprints: Optional[int] = None,
                    reads: Optional[dict] = None) -> dict:
        """A graph request with the client's read policy (uncalled reads, duplicate / QC-fail toggles, footprint
        quality) on the URL,
        as the browser sends graph reads, so both judge the same rows. ``min_footprints``: this call's Min footprints
        (None: the server's default, the browser's 5; -1: all reads, including uncalled)."""
        # One read snapshot (audit 63 D-8): the browser's read filters under the client's read policy and this call's
        # Min footprints, as the browser's graph and Compare requests carry them.
        reads = reads if reads is not None else self._variants_reads(min_footprints=min_footprints)
        if (min_footprints is not None and int(min_footprints) >= 0 and "hide_uncalled" not in reads["query"]
                and self.get_read_policy().get("hide_uncalled") is False):
            # An explicit threshold over the client's "All reads" policy: the graph request says the uncalled rule
            # it implies (audit 63 C-14; the Variants snapshot leaves it to the URL's threshold).
            reads = {**reads, "query": {**reads["query"], "hide_uncalled": "true"}}
        return self._post_json_or_raise(self._variants_url(path, reads), body)

    def _graph_registration(self, registration: Optional[str] = None, contig: Optional[str] = None,
                            target: Optional[str] = None) -> tuple:
        """The registered graph package (by id; else the one comparing a path with ``target`` or with a target on
        ``contig``) and its target binding."""
        regs = (self._get("/api/graph/registrations") or {}).get("registrations") or []
        if registration:
            regs = [r for r in regs if r.get("id") == registration]
        for reg in regs:
            targets = {m.get("target") for m in reg.get("maps") or []}
            for b in reg.get("bindings") or []:
                if b.get("key") not in targets:
                    continue
                if target and b.get("key") != target:
                    continue
                if contig and not target and (b.get("path") or {}).get("contig") != contig:
                    continue
                return reg, b["key"]
        raise ValueError("No registered graph package compares a path with "
                         + (f"the target {target!r}" if target else f"a target on {contig!r}" if contig else "a target")
                         + (f" (registration {registration!r})" if registration else ""))

    def _graph_body(self, feature, registration: Optional[str] = None) -> dict:
        """The registration, revisions and feature fields of a carriers / quantify request."""
        if isinstance(feature, dict) and feature.get("id") and str(feature["id"]).startswith("ins:"):
            feature = feature["id"]
        if isinstance(feature, str):
            target = feature.split(":")[1] if feature.count(":") >= 2 else None
            reg, _t = self._graph_registration(registration, target=target)
        elif isinstance(feature, dict):
            reg, t = self._graph_registration(registration, contig=feature.get("contig"), target=feature.get("target"))
            feature = {**{k: v for k, v in feature.items() if k != "contig"}, "target": feature.get("target") or t}
        else:
            raise ValueError("feature: an insertion id from graph_features(), or {'contig' or 'target', 'position'}")
        return {"registration_id": reg["id"], "revisions": reg["revisions"], "feature": feature}

    def _graph_options(self, options: dict, reads: Optional[dict] = None) -> dict:
        unknown = sorted(set(options) - set(self.GRAPH_CARRIER_OPTIONS))
        if unknown:
            raise ValueError("Unknown graph option(s): " + ", ".join(unknown)
                             + " (options: " + ", ".join(self.GRAPH_CARRIER_OPTIONS) + ")")
        out = {k: v for k, v in options.items() if v is not None}
        if "spanning" not in out and reads is not None:
            # The call's resolved snapshot (browser < client policy < the call's read_filters): one value for the URL
            # and the body (Codex 321 r1: the client policy must not override the call's read_filters).
            out["spanning"] = bool(reads.get("spanning"))
        if "spanning" not in out and self.get_read_policy().get("spanning") is not None:
            # The client's read policy (set_read_policy(spanning=...)) over the browser's checkbox (merge audit 63
            # Codex r1 #6): the call's own, then the client's, then the browser's.
            out["spanning"] = bool(self.get_read_policy()["spanning"])
        if "spanning" not in out:
            # The toolbar's "spanning reads" checkbox, as the browser's card reads it: the call's read snapshot's (one
            # snapshot for the URL and the body, audit 63 Codex m2 #3), else the synced settings (False without one).
            if reads is not None:
                out["spanning"] = bool(reads.get("spanning"))
            else:
                try:
                    out["spanning"] = bool((self.get_browser_settings() or {}).get("spanning_only", False))
                except Exception:
                    out["spanning"] = False
        return out

    def graph_features(self, region=None, min_bp: int = 0, *, target: Optional[str] = None,
                       registration: Optional[str] = None) -> list:
        """Insertions in a target window (at most 50 kb) on any path of the registered graph, as the graph panel
        draws them: each with its ``id`` (for carrier_status / quantify_window / select_carriers), ``bp`` (the
        longest carrier allele), ``position`` (the boundary on the target), ``carrier_paths``, ``non_carrier_paths``,
        ``zygosity`` (heterozygous / homozygous) and each path's carriage (``paths``: interior or junction in its own
        coordinates).

        Args:
            region: ``"chr3:128,630,000-128,680,000"``, ``(chrom, start, end)``, or None for the browser's view.
            min_bp: Only insertions with a carrier allele at least this long.
            target / registration: Which graph target binding / registered package (default: the one on the contig).
        """
        if region is None:
            r = self.get_region()
            chrom, start, end = r["chrom"], int(r["start"]), int(r["end"])
        elif isinstance(region, str):
            chrom, rest = region.replace(",", "").split(":", 1)
            a, b = rest.split("-", 1)
            chrom, start, end = chrom, int(a), int(b)
        else:
            chrom, start, end = region[0], int(region[1]), int(region[2])
        reg, t = self._graph_registration(registration, contig=chrom, target=target)
        reply = self._graph_post("/api/graph/features", {
            "registration_id": reg["id"], "revisions": reg["revisions"], "target": t, "start": start, "end": end,
            "min_bp": int(min_bp)})
        return reply.get("features") or []

    def carrier_status(self, feature, datasets: Optional[Sequence[str]] = None, *, registration: Optional[str] = None,
                       as_dataframe: bool = False, min_footprints: Optional[int] = None,
                       read_filters: Optional[dict] = None, read_ids: Optional[dict] = None,
                       hidden_reads: Optional[dict] = None, **options):
        """Every read's carrier status for one graph insertion: ``carrier``, ``non-carrier`` or ``not covering``.

        Graph rows of a lifted dataset are judged by their path (a carrier path's reads that cover the interior; a
        path with no inserted sequence there: non-carriers at the junction); native reads on the target by CIGAR or
        clip evidence of an insertion of at least ``min_allele_fraction`` of the allele within ``native_window`` bp
        of the boundary (a non-carrier must align across it).

        Args:
            feature: An id from graph_features(), its dict, or ``{"contig": "chr3", "position": <boundary>}``.
            datasets: Dataset ids (default every dataset bound to the graph).
            as_dataframe: Return the per-read table as a pandas DataFrame (else the server's dict).
            min_footprints: Min footprints, as the read track's control (None: the server's default, the browser's 5;
                -1: all reads, including uncalled). Only reads it keeps are counted or give evidence.
            read_filters: This call's read filters (as scan_snps; default the open browser's under set_read_policy):
                one snapshot for the request URL and the ``spanning`` option.
            read_ids: {dataset: [read names]}: only these reads (a panel's subset; [] none). Default: the open
                browser's panel subsets on the feature's target contig.
            hidden_reads: {dataset: [read names]} never counted. Default: the reads hidden with Hide read in the
                open browser (the graph card reads the displayed cohort; Codex audit 63 G4 #4).
            options: ``part`` ("interior", "site", "junction", "flanks"), ``flank`` (500), ``junction`` (150),
                ``spanning`` (default: the browser's "spanning reads" checkbox, else False), ``margin`` (50),
                ``min_allele_fraction`` (0.5), ``native_window`` (50), ``native_non_carriers`` (True).

        Returns ``{"feature", "observations", "reads": [{dataset, id, aid, path, hap, status, evidence}], "counts",
        "notes"}`` (or the reads as a DataFrame).
        """
        reads = self._variants_reads(read_filters, min_footprints=min_footprints)
        body = self._graph_body(feature, registration)
        body["options"] = self._graph_options(options, reads)
        if datasets is not None:
            body["datasets"] = list(datasets)
        body.update(self._graph_cohort(body, read_ids, hidden_reads))
        reply = self._graph_post("/api/graph/carriers", body, reads=reads)
        if as_dataframe:
            return _ensure_pandas().DataFrame(reply.get("reads") or [], columns=["dataset", "id", "aid", "path", "hap", "status", "evidence"])
        return reply

    def _quantify_graph(self, bounds: dict, measures, comparison, seed, q: dict, out_tsv,
                        min_footprints: Optional[int] = None) -> dict:
        g = bounds.pop("graph")
        if bounds:
            raise ValueError("Graph bounds take only 'graph': {'feature', 'part', ...}; got also " + ", ".join(sorted(bounds)))
        if not isinstance(g, dict) or "feature" not in g:
            raise ValueError("bounds={'graph': {'feature': <id>, 'part': 'interior' | 'site' | 'junction' | 'flanks', ...}}")
        g = dict(g)
        feature, registration, datasets = g.pop("feature"), g.pop("registration", None), g.pop("datasets", None)
        cohort_args = (g.pop("read_ids", None), g.pop("hidden_reads", None))
        # (its read filters: one snapshot for the URL and the spanning option, audit 63 Codex m2 #3)
        reads = self._variants_reads(g.pop("read_filters", None), min_footprints=min_footprints)
        body = self._graph_body(feature, registration)
        body["options"] = self._graph_options(g, reads)
        if datasets is not None:
            body["datasets"] = list(datasets)
        if measures is not None:
            body["measures"] = [measures] if isinstance(measures, str) else list(measures)
        comp = comparison or q.pop("comparison", None) or "carriers-datasets"
        if comp == "carriers-dataset":
            comp = "carriers-datasets"
        body["comparison"] = comp
        q.pop("bounds", None)
        if seed is not None:
            q["seed"] = int(seed)
        body["spec"] = q
        body["compute"] = True
        body.update(self._graph_cohort(body, *cohort_args))
        reply = self._graph_post("/api/graph/quantify", body, reads=reads)
        if out_tsv:
            with open(out_tsv, 'w', encoding='utf-8') as handle:
                handle.write(reply['tsv'] + "\n")
        return reply

    def _graph_target_contig(self, body: dict) -> Optional[str]:
        """The contig of a graph request's target (its registration's binding), whichever form names the feature."""
        f = body.get("feature")
        target = f.split(":")[1] if isinstance(f, str) and f.count(":") >= 2 else (f or {}).get("target") if isinstance(f, dict) else None
        try:
            regs = (self._get("/api/graph/registrations") or {}).get("registrations") or []
        except Exception:  # noqa: BLE001 - no server answer: unknown
            return None
        for reg in regs:
            if reg.get("id") != body.get("registration_id"):
                continue
            for b in reg.get("bindings") or []:
                if b.get("key") == target:
                    return (b.get("path") or {}).get("contig")
        return None

    def _graph_cohort(self, body: dict, read_ids: Optional[dict], hidden_reads: Optional[dict]) -> dict:
        """graphCohort (graphPanel/carriers/api.ts): the displayed reads a graph quantification reads (Codex audit 63
        G4 #4). Explicit ``read_ids`` / ``hidden_reads`` as given; else the open browser's Hide read reads, and its panel
        subsets on any chromosome (a Keep only is a read set, as the Variants paths: Codex audit 63 G7 #5)."""
        out: Dict[str, Any] = {}
        if read_ids is not None:
            out["read_ids"] = {str(k): [str(x) for x in v] for k, v in dict(read_ids).items()}
        else:
            scope = (self._browser_variants_state() or {}).get("read_scope")
            got = {ds: sorted(map(str, v.get("read_ids") or [])) for ds, v in (scope or {}).items()
                   if isinstance(v, dict) and v.get("read_ids") is not None}
            if got:
                out["read_ids"] = got
        if hidden_reads is not None:
            out["hidden_reads"] = {str(k): [str(x) for x in v] for k, v in dict(hidden_reads).items()}
        else:
            try:
                sel = self.get_feature_selection() or {}
            except Exception:  # noqa: BLE001 - no browser: nothing hidden
                sel = {}
            hidden = sel.get("hidden_reads") if isinstance(sel.get("hidden_reads"), dict) else {}
            got = {ds: sorted(map(str, v)) for ds, v in hidden.items() if v}
            if got:
                out["hidden_reads"] = got
        return out

    def _graph_carriers_op(self, payload: dict) -> dict:
        return self._post("/api/jupyter/settings", {"graph_carriers": payload})

    def _carrier_reads(self, feature, which, datasets, registration, options) -> tuple:
        whiches = [which] if isinstance(which, str) else list(which)
        allowed = ("carrier", "non-carrier", "not covering")
        whiches = [w[:-1] if w.endswith("s") and w[:-1] in allowed else w for w in whiches]
        bad = [w for w in whiches if w not in allowed]
        if bad:
            raise ValueError(f"which: carriers, non-carriers or not covering (got {', '.join(bad)})")
        status = self.carrier_status(feature, datasets, registration=registration, **options)
        # Every evaluated dataset (its observations, even with no rows), empty when none match.
        reads: Dict[str, Dict[str, List[str]]] = {ob["dataset"]: {} for ob in status.get("observations") or []}
        for r in status.get("reads") or []:
            ds = reads.setdefault(r["dataset"], {})
            if r["status"] in whiches:
                ds.setdefault(r.get("hap") or "", []).append(r["id"])
        return status, whiches, reads

    def select_carriers(self, feature, which="carriers", *, mode: str = "replace",
                        datasets: Optional[Sequence[str]] = None, registration: Optional[str] = None, **options) -> dict:
        """Select a graph insertion's carriers (or ``which="non-carriers"`` / ``"not covering"``, or a list) in
        the open browser: every panel of each dataset (graph host, members and pop-outs) selects its reads, as the
        insertion menu's "Select carriers" does. ``mode``: "replace" or "add" (Shift in the menu). Options as
        carrier_status(). Returns the carrier status the selection came from."""
        if mode not in ("replace", "add"):
            raise ValueError("mode must be 'replace' or 'add'")
        status, whiches, reads = self._carrier_reads(feature, which, datasets, registration, options)
        self._graph_carriers_op({"op": "select", "which": whiches, "mode": mode, "reads": reads,
                                 "feature": status["feature"]["id"]})
        return status

    def filter_carriers(self, feature, which="carriers", *, datasets: Optional[Sequence[str]] = None,
                        registration: Optional[str] = None, **options) -> dict:
        """Show only a graph insertion's carriers (or non-carriers / not covering) in every panel of each dataset
        (the read filter "Keep only carriers" sets; clear_carrier_filter() puts the panels' filters back).
        It replaces the panels' subset, so it reads past it (every read but the hidden ones), as the browser's menu;
        an explicit ``read_ids`` is honoured (Codex audit 63 G7 #18)."""
        options = dict(options)
        options.setdefault("read_ids", {})
        status, whiches, reads = self._carrier_reads(feature, which, datasets, registration, options)
        self._graph_carriers_op({"op": "filter", "which": whiches, "reads": reads, "feature": status["feature"]["id"]})
        return status

    def clear_carrier_filter(self) -> dict:
        """Clear a filter set by filter_carriers() or the insertion menu (other filters stay)."""
        return self._graph_carriers_op({"op": "clear"})

    def split_by_carrier(self, feature, groups=("carriers", "non-carriers"), *, datasets: Optional[Sequence[str]] = None,
                         registration: Optional[str] = None, **options) -> dict:
        """Split each dataset's panel into peer panels by carrier status ("Split by carrier": carriers,
        non-carriers and optionally "not covering"), as ordinary split panels with the same tools and linking."""
        status, whiches, reads = self._carrier_reads(feature, groups, datasets, registration, options)
        by_status: Dict[str, Dict[str, Dict[str, List[str]]]] = {}
        for r in status.get("reads") or []:
            if r["status"] in whiches:
                by_status.setdefault(r["status"], {}).setdefault(r["dataset"], {}).setdefault(r.get("hap") or "", []).append(r["id"])
        self._graph_carriers_op({"op": "split", "which": whiches, "reads": reads, "by_status": by_status,
                                 "feature": status["feature"]["id"], "label": f"{status['feature']['bp']:,} bp insertion"})
        return status

    def set_graph_quant(self, *, axis: Optional[str] = None, part: Optional[str] = None,
                        comparison: Optional[str] = None, measures: Optional[Sequence[str]] = None,
                        feature=None, open: Optional[bool] = None, registration: Optional[str] = None, **options) -> dict:
        """The graph Quantify card's settings in the open browser (saved with the session): ``axis`` ("scaled"
        interior 0-1 or "bp" from the left breakpoint, for the profile along the feature), ``part``, ``comparison``
        ("carriers-datasets", "carriers", "haplotype-datasets", "datasets"), ``measures`` and any carrier option
        (flank, junction, margin, opening_bp, ...). ``feature`` with ``open=True`` opens the card on it; ``open=False``
        closes it."""
        settings: Dict[str, Any] = {}
        for k, v in (("axis", axis), ("part", part), ("comparison", comparison)):
            if v is not None:
                settings[k] = v
        if axis is not None and axis not in ("scaled", "bp"):
            raise ValueError("axis must be 'scaled' or 'bp'")
        if measures is not None:
            settings["measures"] = [measures] if isinstance(measures, str) else list(measures)
        unknown = sorted(set(options) - set(self.GRAPH_CARRIER_OPTIONS))
        if unknown:
            raise ValueError("Unknown graph option(s): " + ", ".join(unknown))
        settings.update({k: v for k, v in options.items() if v is not None})
        payload: Dict[str, Any] = {"op": "settings", "settings": settings}
        if feature is not None:
            # Resolved on the server first, so the card opens on the id (a missing insertion is refused here).
            status = self.carrier_status(feature, registration=registration)
            body = self._graph_body(status["feature"]["id"], registration)
            payload.update(feature=status["feature"]["id"], registration_id=body["registration_id"],
                           revisions=body["revisions"], contig=status["feature"].get("contig"),
                           bp=status["feature"].get("bp"))
        if open is not None:
            payload["open"] = bool(open)
        return self._graph_carriers_op(payload)

    def get_graph_quant(self) -> dict:
        """The graph Quantify card's saved settings and open feature, as the browser reports them."""
        return (self.get_browser_settings() or {}).get("graph_quant") or {}

    def graph_figure(self, *args, **kwargs):
        """Refused: graph panels are drawn by the browser (GRAPH_FIGURE_MESSAGE says where their numbers are)."""
        raise NotImplementedError(self.GRAPH_FIGURE_MESSAGE)

    # ---------- end of the graph carriers (3.2) section ----------

    @staticmethod
    def _quant_hits(hits) -> list:
        """Hits as the server takes them: dicts with chrom, start, end (from / to accepted), id and label; a
        query_hits() row's ``hit`` is unwrapped; a DataFrame's rows are taken."""
        if hasattr(hits, "to_dict"):
            hits = hits.to_dict("records")
        out = []
        for h in hits:
            if not isinstance(h, dict):
                raise ValueError("Each hit is a dict with chrom, start and end (and optionally id, label)")
            h = dict(h.get("hit")) if isinstance(h.get("hit"), dict) else dict(h)
            if "from" in h and "start" not in h:
                h["start"] = h.pop("from")
            if "to" in h and "end" not in h:
                h["end"] = h.pop("to")
            if h.get("hit_id") and not h.get("id"):
                h["id"] = h["hit_id"]
            out.append(h)
        return out

    def _post_json_or_raise(self, path: str, body: dict, timeout: float = 1800) -> dict:
        """POST and return the JSON answer; the server's own message on an error."""
        r = self._http_session().post(f"{self.url}{path}", json=body, timeout=timeout)
        try:
            reply = r.json()
        except Exception:
            reply = {}
        if r.status_code != 200:
            raise RuntimeError(reply.get('error') or reply.get('detail') or r.text[:300] or f"{path} failed ({r.status_code})")
        return reply

    # ---------- Find sequence ----------

    def get_sequence_search_status(self) -> dict:
        """Whether the loaded genome is searchable, whether BLAST and its database are ready, and the defaults."""
        return self._get("/api/sequence_search/status")

    def find_sequence(self, sequence: str, mode: str = None, max_mismatches: int = None, evalue: float = None,
                      max_hits: int = None, min_length: int = None, exact_max_length: int = None,
                      blast_task: str = None, wait: bool = True, timeout: float = 600,
                      poll_interval: float = 0.5) -> dict:
        """Find a sequence in the loaded genome (Find sequence): exact matches (with mismatches) or BLAST.

        ``sequence`` may be FASTA or have spaces and numbers. Options left None take the server's defaults
        (:meth:`get_sequence_search_status`). With ``wait`` the finished job is returned (its hits in
        ``job["result"]["hits"]``); otherwise
        the job to poll with :meth:`get_sequence_search_job`. Not on a public server.
        """
        body: Dict[str, Any] = {"sequence": str(sequence)}
        for key, value in (("mode", mode), ("max_mismatches", max_mismatches), ("evalue", evalue),
                           ("max_hits", max_hits), ("min_length", min_length),
                           ("exact_max_length", exact_max_length), ("blast_task", blast_task)):
            if value is not None:
                body[key] = value
        job = self._post("/api/sequence_search", body)
        if job.get("success") is False or not wait:
            return job
        job_id = job.get("job_id") or (job.get("job") or {}).get("id")
        if not job_id or job.get("status") in ("done", "error", "cancelled"):
            return job
        import time
        deadline = time.monotonic() + float(timeout)
        while True:
            state = self.get_sequence_search_job(job_id)
            if state.get("status") not in ("queued", "running", "pending"):
                return state
            if time.monotonic() > deadline:
                raise TimeoutError(f"Sequence search {job_id} still running after {timeout} s")
            time.sleep(float(poll_interval))

    def get_sequence_search_job(self, job_id: str) -> dict:
        """A sequence search job's status and, when done, its hits."""
        return self._get(f"/api/sequence_search/jobs/{job_id}")

    def cancel_sequence_search(self, job_id: str) -> dict:
        """Cancel a running sequence search."""
        return self._delete(f"/api/sequence_search/jobs/{job_id}")

    def add_sequence_search_track(self, job_id: str, label: str = None) -> dict:
        """A finished search's hits as a temporary annotation track (this session only)."""
        return self._post(f"/api/sequence_search/jobs/{job_id}/track", {"label": label} if label else {})

    # ---------- Recent and pinned genomes, annotation ----------

    def get_recent_genomes(self, limit: int = None) -> dict:
        """Pinned genomes (in pin order) and recent ones: ``{"pinned": [...], "recent": [...], "max": n}``.
        Each entry has a ``key`` for the calls below. Local work only (not on public servers or tour tabs)."""
        return self._get("/api/recent_genomes", params={"limit": int(limit)} if limit is not None else None)

    def pin_genome(self, key: str, pinned: bool = True) -> dict:
        """Pin (or unpin) a recent genome."""
        return self._post("/api/recent_genomes/pin", {"key": key, "pinned": bool(pinned)})

    def unpin_genome(self, key: str) -> dict:
        """Unpin a genome (it stays among the recent ones)."""
        return self.pin_genome(key, pinned=False)

    def reorder_pinned_genomes(self, keys: Sequence[str]) -> dict:
        """Put the pinned genomes in this order."""
        return self._post("/api/recent_genomes/reorder", {"keys": list(keys)})

    def remove_recent_genome(self, key: str) -> dict:
        """Forget one recent genome."""
        return self._post("/api/recent_genomes/remove", {"key": key})

    def clear_recent_genomes(self) -> dict:
        """Forget the recent genomes (pinned ones stay)."""
        return self._post("/api/recent_genomes/clear", {})

    def open_recent_genome(self, key: str, confirm_large: bool = False, progress=None) -> dict:
        """Load a pinned or recent genome in one step (a registry genome with its annotation, or a local FASTA
        with its paired annotation). What is loaded already is kept; a missing file is reported.
        ``progress(status)`` (optional, default None) hears of a registry genome's download as
        :meth:`load_genome` does (returning ``False`` cancels it); a local FASTA does not download, so it is never
        called for one."""
        body = {"key": key, "confirm_large": bool(confirm_large)}
        genome_id = key[len("registry:"):] if isinstance(key, str) and key.startswith("registry:") else None
        if progress is None or not genome_id:
            return self._post_response("/api/recent_genomes/open", data=body, timeout=1800).json()
        return self._with_download_progress(
            genome_id, progress,
            lambda token: self._post_response("/api/recent_genomes/open", data=body, params={"download_token": token},
                                              timeout=4 * 3600).json())

    def get_annotation_status(self) -> dict:
        """Whether the loaded reference has a gene annotation, and the one that can be loaded for it (as the
        browser's "No genes loaded for dm6 · Load dm6 genes" prompt decides):

        ``{"loaded", "gene_count", "genome_id" (the registry annotation loaded, else None), "fits",
        "reference": {kind, label, assembly}, "downloadable" (the catalog annotation can be loaded here: load it
        with reset_annotation(target["genome_id"])), "target" ({genome_id, name, gtf_label, cached} or None),
        "can_upload_gtf" (a local FASTA with no known annotation: give one with load_gtf)}``."""
        check = self._get("/api/genome/check")
        annotation = check.get("annotation") or {}
        reference = check.get("reference") or {}
        target = annotation.get("target")
        loaded = bool(annotation.get("loaded"))
        return {
            "loaded": loaded,
            "gene_count": int(annotation.get("gene_count") or 0),
            "genome_id": annotation.get("genome_id"),
            "fits": annotation.get("fits"),
            "reference": {k: reference.get(k) for k in ("kind", "label", "assembly")},
            "downloadable": bool(not loaded and target and annotation.get("can_reset")),
            "target": target,
            # Not on a public server (it refuses uploads and annotation loads), as the browser offers it.
            "can_upload_gtf": bool(not loaded and not target and reference.get("kind") == "fasta"
                                   and check.get("can_load_genomes", True)),
        }

    def reset_annotation(self, genome_id: str, confirm_large: bool = False, progress=None) -> dict:
        """Use the registry genome's own annotation in place of the loaded one ("Reset to <genome> genes"); the
        FASTA stays. Local work only. ``progress(status)`` (optional, default None) is called while the
        annotation downloads and is indexed (:meth:`genome_download_progress`); returning ``False`` cancels it:
        the answer has ``cancelled`` and the loaded annotation stays."""
        params = {"genome_id": genome_id}
        if confirm_large:
            params["confirm_large"] = "true"
        if progress is None:
            return self._post_response("/api/genome/reset_annotation", params=params, timeout=1800).json()
        return self._with_download_progress(
            genome_id, progress,
            lambda token: self._post_response("/api/genome/reset_annotation", params={**params, "download_token": token},
                                              timeout=4 * 3600).json())

    def attach_panel_genome(self, dataset_ids, genome_id: str | None = None, fasta_path: str | None = None,
                            gtf_path: str | None = None, contigs: bool = False, span: int = 10_000,
                            confirm_large: bool = False, progress=None) -> dict:
        """Give datasets a reference of their own (a registry genome, a FASTA and annotation, or their own
        contigs) beside the main genome. A registry download over the warning size answers
        ``needs_confirmation`` with ``download`` (url, bytes, threshold): its FASTA, nothing is attached; its
        annotation, the sequence is attached without genes. Call again with ``confirm_large=True`` to download it.
        Local work only. ``progress(status)`` (optional, default None) hears of a registry genome's download as
        :meth:`load_genome` does (returning ``False`` cancels it); local files do not download, so it is never
        called for them."""
        ids = [dataset_ids] if isinstance(dataset_ids, str) else list(dataset_ids)
        body = {"dataset_ids": ids, "contigs": bool(contigs), "span": int(span), "confirm_large": bool(confirm_large)}
        for name, value in (("genome_id", genome_id), ("fasta_path", fasta_path), ("gtf_path", gtf_path)):
            if value:
                body[name] = value
        if progress is None or not genome_id:
            return self._post_response("/api/panel_genomes/attach", data=body, timeout=1800).json()
        return self._with_download_progress(
            genome_id, progress,
            lambda token: self._post_response("/api/panel_genomes/attach", data=body, params={"download_token": token},
                                              timeout=4 * 3600).json())

    def detach_panel_genome(self, dataset_ids) -> dict:
        """These datasets use the main genome again (a reference no dataset uses is closed)."""
        ids = [dataset_ids] if isinstance(dataset_ids, str) else list(dataset_ids)
        return self._post_response("/api/panel_genomes/detach", data={"dataset_ids": ids}).json()

    # ---------- FiberHMM runs (this computer) ----------

    # DddA CpG mask values: a policy (fiberhmm-call --cpg-mask-policy; consensus input.ddda_cpg_mask_policy) or "off"
    # (fiberhmm-call --no-use-m5c; consensus input.ddda_m5c_correction=False), for organisms without CpG methylation
    # such as Drosophila. None everywhere: FiberHMM's default (unmethylated-only), nothing is sent.
    DDDA_CPG_MASKS = ("unmethylated-only", "methylated-only", "off")

    @classmethod
    def _cpg_mask(cls, value) -> Optional[str]:
        if value is None:
            return None
        if value not in cls.DDDA_CPG_MASKS:
            raise ValueError(f"ddda_cpg_mask must be one of {', '.join(cls.DDDA_CPG_MASKS)} (or None: FiberHMM's "
                             "default)")
        return str(value)

    def _run_body(self, samples, reference, enzyme, output_root, regions, cores, options, min_mapq,
                  input_kind, basecall, nuc_recall_policy=None, ddda_cpg_mask=None) -> dict:
        opts = dict(options or {})
        if min_mapq is not None:
            opts["min_mapq"] = int(min_mapq)
        if nuc_recall_policy is not None:
            opts["nuc_recall_policy"] = str(nuc_recall_policy)
        cpg = self._cpg_mask(ddda_cpg_mask)
        if cpg is not None:
            if str(enzyme).lower() != "ddda":
                raise ValueError("ddda_cpg_mask is a DddA setting (enzyme='ddda')")
            opts["cpg_mask_policy"] = cpg
        body: Dict[str, Any] = {
            "samples": [dict(s) for s in samples], "reference": dict(reference or {}), "enzyme": enzyme,
            "output_root": str(output_root or ""), "regions": list(regions or []), "cores": int(cores or 0),
            "options": opts, "input_kind": input_kind,
        }
        if basecall:
            body["basecall"] = dict(basecall)
        return body

    def validate_fiberhmm_run(self, samples: Sequence[dict], reference: dict, enzyme: str = "dddb",
                              output_root: str = "", regions: Sequence[str] = None, cores: int = 0,
                              options: dict = None, min_mapq: int = None, input_kind: str = "reads",
                              basecall: dict = None, nuc_recall_policy: str = None,
                              ddda_cpg_mask: str = None) -> dict:
        """Check a FiberHMM run as the Run wizard does (no job starts): errors, warnings and each job's command.

        ``samples``: ``[{"name": ..., "files": [{"path": ...}, ...]}]`` (see :meth:`scan_run_inputs`).
        ``min_mapq``: the alignment MAPQ filter; every new run passes ``--min-mapq`` explicitly (default 0).
        ``nuc_recall_policy``: ``"conservative"`` (default) or ``"topology"`` (Hia5 and DddB only; it keeps
        fragment structure in nucleosome recall and works well on some ONT Hia5 data).
        ``ddda_cpg_mask`` (DddA only): the CpG mask, ``"unmethylated-only"`` (FiberHMM's default),
        ``"methylated-only"`` or ``"off"`` (``--no-use-m5c``: organisms without CpG methylation, such as
        Drosophila; refused with the reason by a pipeline without it). None: FiberHMM's default, nothing is passed.
        """
        return self._post("/api/pipeline/validate", self._run_body(samples, reference, enzyme, output_root, regions,
                                                                  cores, options, min_mapq, input_kind, basecall,
                                                                  nuc_recall_policy, ddda_cpg_mask))

    def run_fiberhmm(self, samples: Sequence[dict], reference: dict, enzyme: str = "dddb", output_root: str = "",
                     regions: Sequence[str] = None, cores: int = 0, options: dict = None, min_mapq: int = None,
                     input_kind: str = "reads", basecall: dict = None, nuc_recall_policy: str = None,
                     ddda_cpg_mask: str = None) -> dict:
        """Start FiberHMM runs (one job per sample) as the Run wizard does; returns the jobs. ``min_mapq`` is
        passed explicitly (``--min-mapq``). ``nuc_recall_policy`` and ``ddda_cpg_mask``: as
        :meth:`validate_fiberhmm_run`. Local servers only; on a lab server, members' runs follow its rules."""
        return self._post("/api/pipeline/jobs", self._run_body(samples, reference, enzyme, output_root, regions,
                                                              cores, options, min_mapq, input_kind, basecall,
                                                              nuc_recall_policy, ddda_cpg_mask))

    def get_pipeline_status(self) -> dict:
        """What the Run wizard offers on this server: whether fiberhmm-pipeline is installed, the chemistries,
        references, default options, and ``cpg_mask_policies`` (the DddA CpG mask values this FiberHMM takes: its
        --cpg-mask-policy choices, and ``"off"`` when it has --no-use-m5c; None when they cannot be read)."""
        return self._get("/api/pipeline/status")

    def scan_run_inputs(self, paths: Sequence[str], input_kind: str = "reads") -> dict:
        """Read files, folders and zips as the Run wizard does: the samples found (for :meth:`run_fiberhmm`)."""
        return self._post("/api/pipeline/scan", {"paths": list(paths), "input_kind": input_kind})

    def get_pipeline_jobs(self) -> List[dict]:
        """FiberHMM run jobs on this server."""
        return list(self._get("/api/pipeline/jobs").get("jobs") or [])

    def get_pipeline_job(self, job_id: str) -> dict:
        """One run job: its status, progress, command and outputs."""
        return self._get(f"/api/pipeline/jobs/{job_id}")

    def get_pipeline_job_log(self, job_id: str) -> str:
        """A run job's log (plain text)."""
        return self._get_response(f"/api/pipeline/jobs/{job_id}/log").text

    def cancel_pipeline_job(self, job_id: str) -> dict:
        """Cancel a run job."""
        return self._post(f"/api/pipeline/jobs/{job_id}/cancel", {})

    def recall_library_entry(self, entry_id: str, dry_run: bool = True, plan_id: str = None, cores: int = None,
                             outdir: str = None, input: str = None, keep_old: Sequence[str] = None,
                             ddda_cpg_mask: str = None) -> dict:
        """Re-call a library dataset with the current FiberHMM, keeping its run's settings (the recorded MAPQ
        included). ``dry_run`` returns the plan with its ``plan_id``; start it with ``dry_run=False`` and that
        ``plan_id`` (exactly that plan runs). ``keep_old``: default changes to undo. ``ddda_cpg_mask`` (DddA
        datasets): the CpG mask for the re-call in place of the original's (values as
        :meth:`validate_fiberhmm_run`; give it again when starting the plan). The plan's ``settings.cpg_mask``
        (``header.cpg_mask`` for a header re-call) lists the recorded and chosen masks and this FiberHMM's choices;
        an answer with ``success`` false says why a mask cannot be used."""
        body: Dict[str, Any] = {"dry_run": bool(dry_run)}
        if plan_id:
            body["plan_id"] = plan_id
        if cores is not None:
            body["cores"] = int(cores)
        if outdir:
            body["outdir"] = str(outdir)
        if input:
            body["input"] = str(input)
        if keep_old:
            body["keep_old"] = list(keep_old)
        cpg = self._cpg_mask(ddda_cpg_mask)
        if cpg is not None:
            body["cpg_mask_policy"] = cpg
        return self._post(f"/api/library/entries/{entry_id}/recall", body)

    # =========================================================================
    # Feature hub (3.2): Find, Compare and Quantify from Python
    # =========================================================================
    # Every hub feature has a method here, a Python twin, or a refusal that says what to use instead
    # (docs/jupyter-api.md, "Feature hub"). Find tabs wrap the panels' own endpoints (/api/footprint/consensus/*,
    # /api/accessibility/*, /api/nuc/*); Compare wraps /api/hub/assoc/jobs and /api/plots/differential; Combinations
    # runs the browser engine's Python twin (browser/services/class_combinations.py) on /api/features/states.

    HUB_CLASS_ENGINES = ("lattice_recaller", "staged_native_families")
    HUB_SCOPES = ("view", "region", "peaks")
    QUANT_COMPARISONS = ("clusters", "datasets", "clusters-datasets", "pools", "selection")
    QUANT_COMPUTED_COMPARISONS = ("clusters", "datasets", "clusters-datasets", "pools")
    QUANT_BOUNDS = ("window", "region", "sites", "hits")
    HUB_FEATURE_STATE_BATCH = 16      # services/feature_states.py MAX_FEATURES
    NUC_PATCH_KEYS = ("window", "chromosomes", "params", "nMolecules", "nPatches", "kinds", "nPatchesByKind",
                      "patchStats", "stack", "assignments", "references", "referenceSources", "shareDefinitions", "errors")
    NFR_PACK_MESSAGE = ("NFR families need the NFR analysis pack (browser/lab, 'Analysis features'), which this "
                        "FiberBrowser server doesn't have: /api/accessibility is not served. Use a FiberBrowser release "
                        "build (every release includes it), or run fiberhmm's accessibility workflow directly.")
    QUANT_SELECTION_MESSAGE = (
        "Quantify by selection (comparison='selection') groups reads by the selected classes' states, not a view's "
        "clusters: use quantify(comparison='selection', classes=...) (the hub Quantify tab's Python twin), or set it up "
        "in the open browser with set_quant_spec(comparison='selection', selection_group_by=[...]).")
    QUANT_SELECTION_HITS_MESSAGE = (
        "Quantify by selection with selected hits (comparison='selection' with bounds='hits' or hits=) is computed "
        "by the browser's hub Quantify tab only: here the selection's measures are the classes' per-read shares, which "
        "no bounds change. Quantify by selection without hits, or the hits by 'datasets' / 'clusters'.")
    QUANT_HITS_WITH_WINDOWS_MESSAGE = (
        "Give windows or hits, not both: selected hits are bounds of their own (each read-hit pair one unit). "
        "Quantify the hits with quantify(spec, hits=[...]) and the windows with quantify(spec, windows=[...]).")
    QUANT_FIGURE_MESSAGE = (
        "A Quantify table has no headless figure: its bars are drawn by the browser's Quantify card "
        "(figure(tracks=['quantify']) is refused for the same reason). Use the table here (result['tsv'], "
        "result['result']['cells']) to plot it, or set_quant_spec(...) and open_quantify() and export the card.")

    @staticmethod
    def _hub_twin(name: str):
        """A browser engine's Python twin (browser/services/<name>.py), loaded by path: it sits next to this file in
        a source checkout and in the installed package, and needs only the standard library."""
        import importlib.util
        import os
        import sys
        key = f"fiberbrowser_hub_twin_{name}"
        if key in sys.modules:
            return sys.modules[key]
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser", "services", f"{name}.py")
        spec = importlib.util.spec_from_file_location(key, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
        return module

    def _hub_request(self, method: str, path: str, body: Optional[dict] = None, params: Optional[dict] = None,
                     timeout: float = 120) -> Any:
        """One hub request: the JSON answer, or HubRequestError with the server's own message and status. The
        client's read policy (set_read_policy: uncalled reads, duplicates / QC-fail, footprint quality) rides on the
        URL, as the browser sends its read filters with every analysis request; a call's own params win."""
        kwargs: Dict[str, Any] = {"timeout": timeout}
        # The call's own Min footprints decides the uncalled rule as elsewhere (-1: All reads, so hide_uncalled false).
        params = {**self._add_read_policy_params({}, min_footprints=(params or {}).get("min_footprints")), **(params or {})}
        if params:
            kwargs["params"] = params
        if method == "post":
            kwargs["json"] = body if body is not None else {}
        r = getattr(self._http_session(), method)(f"{self.url}{path}", **kwargs)
        try:
            reply = r.json()
        except Exception:  # noqa: BLE001 - a non-JSON answer (an error page)
            reply = None
        if r.status_code >= 400:
            detail = reply.get("detail") or reply.get("error") if isinstance(reply, dict) else None
            raise HubRequestError(r.status_code, str(detail or (getattr(r, "text", "") or "")[:300] or f"{path} failed"), path)
        return reply

    # ------------------------------------------------------------------ live scans (fiberhmm-scan in the browser)

    SCAN_DEFAULT_MODULES = ("fp", "nfr")   # the Scan dialog's (hub/ScanDialog.tsx DEFAULT_MODULES), where available

    def _scan_request(self, datasets, modules, *, scope: str = "view", region=None, bed: Optional[str] = None,
                      genes: Optional[Sequence[str]] = None, flank: Optional[int] = None, regions=None,
                      parameters: Optional[dict] = None, caps: Optional[dict] = None,
                      include_duplicates: Optional[bool] = None, include_qcfail: Optional[bool] = None,
                      workers: Optional[int] = None, min_footprints: Optional[int] = None,
                      hide_uncalled: Optional[bool] = None, min_fp_quality: Optional[int] = None,
                      signal_filters=None, spanning: Optional[bool] = None, max_terminal_gap: Optional[int] = None,
                      **extra) -> tuple:
        """(body, params) as the browser's Scan dialog sends them (hub/api.ts ScanRequest; the read filters on the URL,
        as every hub request's). ``datasets``: None, the BAM datasets (the dialog's scannable ones). ``modules``:
        None, the dialog's default (fp and nfr, those this FiberHMM has). ``scope``: ``view`` (``region`` or the
        browser's view), ``bed``, ``genes`` or ``regions`` ([(chrom, start, end), ...]). Read filters (None: the
        client's read policy, else the server's defaults): ``min_footprints`` (-1: all reads, including uncalled),
        ``hide_uncalled``, ``min_fp_quality``, ``signal_filters`` (as for :meth:`label_states`), ``include_duplicates``,
        ``include_qcfail``; a scan applies those this FiberHMM supports (the plan's ``note`` names any it cannot).
        ``max_terminal_gap`` (Max gap, bp; 0: off): this call's, else the client's (3.1.4: a scan applies Max gap, and an
        opened scan made without it is reused when no read it kept has a terminal gap above it; the plan's
        ``coverage[module]['reuse']`` / ``['notReused']`` say why). Spanning reads only is not a scan filter (refused).
        ``extra``: any other request field the server accepts
        (e.g. its opt-in read-policy switches), sent as given."""
        if spanning:
            raise ValueError("Scans read every read over their regions: Spanning reads only is not a scan filter")
        if modules is None:
            have = {m.get("name") for m in (self.scan_available() or {}).get("modules") or []}
            modules = [m for m in self.SCAN_DEFAULT_MODULES if m in have]
        if isinstance(modules, str):
            modules = [modules]
        if not modules:
            raise ValueError("Name the scan modules (see scan_available()['modules'])")
        if scope not in ("view", "bed", "genes", "regions"):
            raise ValueError("scope must be 'view', 'bed', 'genes' or 'regions'")
        if datasets is None:
            datasets = [str(d["id"]) for d in self.get_datasets() if d.get("data_type") in ("bam", "bam_livelift")]
            if not datasets:
                raise ValueError("No BAM dataset to scan")
        body: Dict[str, Any] = {"datasets": self._hub_datasets(datasets), "modules": [str(m) for m in modules], "scope": scope}
        if scope == "view":
            if region is None:
                r = self.get_region() or {}
                chrom, start, end = r.get("chrom"), r.get("start"), r.get("end")
            elif isinstance(region, str):
                chrom, _, span = region.replace(",", "").rpartition(":")
                start, _, end = span.partition("-")
            else:
                chrom, start, end = region
            if not chrom or start in (None, "") or end in (None, "") or int(end) <= int(start):
                raise ValueError("region is 'chr:start-end' or (chrom, start, end) with start < end")
            body.update(chrom=str(chrom), start=int(start), end=int(end))
        elif scope == "bed":
            if not bed:
                raise ValueError("scope='bed' needs bed=<path>")
            body["bed"] = str(bed)
        elif scope == "genes":
            if not genes:
                raise ValueError("scope='genes' needs genes=[...]")
            body["genes"] = [str(g) for g in genes]
            if flank is not None:
                body["flank"] = int(flank)
        else:
            if not regions:
                raise ValueError("scope='regions' needs regions=[(chrom, start, end), ...]")
            body["regions"] = [[str(c), int(a), int(b)] for c, a, b in regions]
        if parameters:
            body["parameters"] = dict(parameters)
        if caps:
            body["caps"] = dict(caps)
        policy = self._read_policy_values(include_duplicates=include_duplicates, include_qcfail=include_qcfail)
        body["include_duplicates"] = bool(policy.get("include_duplicates", False))
        body["include_qcfail"] = bool(policy.get("include_qcfail", False))
        if workers is not None:
            body["workers"] = int(workers)
        body.update(extra)
        params = self._explicit_read_params(min_footprints=min_footprints, hide_uncalled=hide_uncalled,
                                            min_fp_quality=min_fp_quality, include_duplicates=body["include_duplicates"],
                                            include_qcfail=body["include_qcfail"])
        if signal_filters is not None:
            params["signal_filters"] = json.dumps(self._signal_filter_dict(signal_filters), sort_keys=True)
        if spanning is not None:
            # (an explicit spanning=False is sent, so a client policy with Spanning on is not put in its place; 3.1.4
            # merge Codex #2)
            params["spanning"] = "false"
        if max_terminal_gap is not None:
            if int(max_terminal_gap) < 0:
                raise ValueError("max_terminal_gap is a length in bp >= 0 (0: Hide terminal gaps off)")
            params["max_terminal_gap"] = int(max_terminal_gap)
        return body, params

    @staticmethod
    def _explicit_read_params(*, min_footprints=None, hide_uncalled=None, min_fp_quality=None, include_duplicates=None,
                              include_qcfail=None) -> dict:
        """A call's explicit read filters as URL params (they win over the client's read policy in _hub_request). An
        explicit Min footprints decides the uncalled rule (-1: shown; >= 0: hidden); a contradicting hide_uncalled is
        refused, as the browser can't ask for it."""
        params: Dict[str, Any] = {}
        if min_footprints is not None:
            mf = int(min_footprints)
            if mf < -1:
                raise ValueError("min_footprints is an integer >= -1 (-1: all reads, including uncalled)")
            if hide_uncalled is not None and bool(hide_uncalled) != (mf >= 0):
                raise ValueError("min_footprints=-1 shows uncalled reads and a threshold >= 0 hides them: "
                                 "give min_footprints alone (hide_uncalled follows it)")
            params["min_footprints"] = mf
            params["hide_uncalled"] = "true" if mf >= 0 else "false"
        elif hide_uncalled is not None:
            params["hide_uncalled"] = str(bool(hide_uncalled)).lower()
        if min_fp_quality is not None:
            params["min_fp_quality"] = int(min_fp_quality)
        if include_duplicates is not None:
            params["include_duplicates"] = str(bool(include_duplicates)).lower()
        if include_qcfail is not None:
            params["include_qcfail"] = str(bool(include_qcfail)).lower()
        return params

    def scan_available(self) -> dict:
        """Whether live scans can run here (FiberHMM with fiberhmm.scan) and which modules exist."""
        return self._hub_request("get", "/api/scan/available")

    @staticmethod
    def _scan_call_args(args: tuple, request: dict) -> dict:
        """FiberBrowser 3.1.4's published scan signature, ``(datasets, modules, chrom, start, end, scope='view',
        parameters=None)`` positional or by name, mapped onto this API's ``region`` / ``scope`` / ``parameters``."""
        names = ("chrom", "start", "end", "scope", "parameters")
        if len(args) > len(names):
            raise TypeError(f"at most {2 + len(names)} positional arguments (datasets, modules, chrom, start, end, "
                            "scope, parameters)")
        given = dict(zip(names, args))
        for k in names:
            if k in given and k in request:
                raise TypeError(f"{k} given twice")
        req = dict(request)
        req.update({k: v for k, v in given.items() if k in ("scope", "parameters")})
        loc = {k: given.get(k, req.pop(k, None)) for k in ("chrom", "start", "end")}
        if any(v is not None for v in loc.values()):
            if req.get("region") is not None:
                raise TypeError("give region= or chrom/start/end, not both")
            if any(v is None for v in loc.values()):
                raise TypeError("chrom, start and end go together")
            req["region"] = (loc["chrom"], loc["start"], loc["end"])
        return req

    def plan_scan(self, datasets=None, modules=None, *args, **request) -> dict:
        """What a live scan would compute (the Scan dialog's plan): units, what open scans already cover, the read
        policy (``readPolicy``), any read filter this FiberHMM cannot apply (``note``) and the equivalent
        ``fiberhmm-scan`` command line. Arguments as :meth:`run_scan`; nothing runs."""
        body, params = self._scan_request(datasets, modules, **self._scan_call_args(args, request))
        return self._hub_request("post", "/api/scan/plan", body, params=params or None)

    def start_scan(self, datasets=None, modules=None, *args, **request) -> dict:
        """Start the live scan :meth:`plan_scan` describes and return the queued job (its ``coverage`` carries the same
        ``reuse`` / ``notReused`` reasons); follow it with :meth:`get_scan_job`. As ``run_scan(..., wait=False)``
        (FiberBrowser 3.1.4's name)."""
        return self.run_scan(datasets, modules, wait=False, **self._scan_call_args(args, request))

    def run_scan(self, datasets=None, modules=None, *, wait: bool = True, timeout: float = 3600,
                 poll_interval: float = 2.0, **request) -> dict:
        """Start a live scan (the same engine as ``fiberhmm-scan``) into the browser's scan cache, as the Scan dialog
        does. Arguments and read filters as :meth:`_scan_request` (check :meth:`plan_scan`'s ``note`` first: a filter
        this FiberHMM cannot apply is named there). ``wait``: poll until it finishes and return the final job
        (``status``: ``complete``, ``cancelled`` or ``error``; its ``scans`` are open in the server session:
        :meth:`list_scans`, :meth:`get_feature_sets`); else the queued job. One scan runs per session; on a timeout
        the scan goes on (:meth:`cancel_scan` stops it)."""
        body, params = self._scan_request(datasets, modules, **self._scan_call_args((), request))
        job = self._hub_request("post", "/api/scan/jobs", body, params=params or None)
        if not wait:
            return job
        return self._hub_wait(f"/api/scan/jobs/{job['job_id']}", job, timeout=timeout, poll_interval=poll_interval,
                              what="Scan")

    def get_scan_jobs(self) -> List[dict]:
        """This session's live scan jobs (newest kept)."""
        return list((self._hub_request("get", "/api/scan/jobs") or {}).get("jobs") or [])

    def get_scan_job(self, job_id: str) -> dict:
        return self._hub_request("get", f"/api/scan/jobs/{job_id}")

    def cancel_scan(self, job_id: str) -> dict:
        """Cancel a live scan (units already written stay in the cache)."""
        return self._hub_request("delete", f"/api/scan/jobs/{job_id}")

    def list_scans(self) -> List[dict]:
        """The scans open in this session (opened directories and the browser's own scan cache)."""
        return list((self._hub_request("get", "/api/scan/list") or {}).get("scans") or [])

    def open_scan(self, path: str) -> dict:
        """Open a ``fiberhmm-scan`` output directory: its manifest, dataset bindings and hub feature sets."""
        return self._hub_request("post", "/api/scan/open", {"path": str(path)})

    def close_scan(self, scan_id: str) -> bool:
        return bool((self._hub_request("delete", f"/api/scan/{scan_id}") or {}).get("closed"))

    def _hub_wait(self, path: str, job: dict, *, timeout: float, poll_interval: float, what: str,
                  running=("queued", "running", "cancelling", "pending")) -> dict:
        """Poll ``path`` until the job leaves the running states."""
        import time
        deadline = time.monotonic() + float(timeout)
        while job.get("status") in running:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"{what} {job.get('job_id')} still running after {timeout} s")
            time.sleep(max(0.0, min(float(poll_interval), left)))
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"{what} {job.get('job_id')} still running after {timeout} s")
            # The poll itself never outlasts the deadline (a slow answer past it is a timeout, not a late success).
            try:
                job = self._hub_request("get", path, timeout=left)
            except Exception as error:   # noqa: BLE001 - the transport's own timeout type varies
                if deadline - time.monotonic() <= 0:
                    raise TimeoutError(f"{what} {job.get('job_id')} still running after {timeout} s") from error
                raise
            if time.monotonic() > deadline:
                # An answer that arrived after the wait ended is a timeout, whatever it says (audit 63 e1).
                raise TimeoutError(f"{what} {job.get('job_id')} not finished within {timeout} s")
        return job

    def _hub_datasets(self, datasets) -> List[str]:
        if datasets is None:
            ids = [str(d.get("id")) for d in self.get_datasets() if d.get("id")]
        elif isinstance(datasets, str):
            ids = [datasets]
        else:
            ids = [str(d) for d in datasets]
        if not ids:
            raise ValueError("Open a dataset first (no datasets to analyse)")
        return ids

    def _hub_region(self, scope: str, chrom=None, start=None, end=None, region: str = None) -> dict:
        """The region a Find run analyses, as the panels choose it: this view, typed coordinates or the selected
        peaks; with ``region_source`` / ``region_label`` recorded with the run."""
        if scope == "matched":
            raise ValueError("Matched windows (the selected-region analysis over a BED's windows) run in the browser's "
                             "Footprints tab; from Python give scope='view', 'region' (with chrom, start, end) or 'peaks'.")
        if scope not in self.HUB_SCOPES:
            raise ValueError(f"scope must be one of {', '.join(self.HUB_SCOPES)}")
        if region:
            # The last colon: a contig name may hold one (a meta-locus is 'meta:<pool>').
            chrom, _, span = str(region).replace(",", "").rpartition(":")
            start, _, end = span.partition("-")
            if not chrom or not start or not end:
                raise ValueError("region is 'chr:start-end'")
        if chrom is not None or start is not None or end is not None:
            if chrom is None or start is None or end is None or int(end) <= int(start):
                raise ValueError("Give chrom, start and end (start < end), or region='chr:start-end'")
            return dict(chrom=str(chrom), start=int(start), end=int(end), region_source="custom",
                        region_label="the typed region")
        if scope == "region":
            raise ValueError("scope='region' needs chrom, start and end (or region='chr:start-end')")
        if scope == "peaks":
            peaks = self.get_peaks(selected_only=True, as_dataframe=False) or []
            chroms = {p.get("chrom") for p in peaks}
            if not peaks:
                raise ValueError("No peak is selected in the browser (select one, or use scope='view')")
            if len(chroms) != 1:
                raise ValueError("The selected peaks are on different chromosomes")
            return dict(chrom=str(chroms.pop()), start=int(min(p["start"] for p in peaks)), end=int(max(p["end"] for p in peaks)),
                        region_source="peaks", region_label="the selected peak" if len(peaks) == 1 else "the selected peaks")
        view = self.get_region() or {}
        if not view.get("chrom") or view.get("start") is None or view.get("end") is None:
            raise ValueError("The browser has no view yet: go to a region first, or give chrom, start and end")
        return dict(chrom=str(view["chrom"]), start=int(view["start"]), end=int(view["end"]), region_source="view",
                    region_label="this view")

    # ---------- Find classes (footprint classes) ----------

    def find_classes(self, scope: str = "view", stringency: Optional[float] = None, engine: str = "lattice_recaller", *,
                     datasets: Union[str, Sequence[str], None] = None, chrom: str = None, start: int = None,
                     end: int = None, region: str = None, parameters: Optional[dict] = None, wait: bool = True,
                     timeout: float = 3600, poll_interval: float = 1.0, ddda_cpg_mask: Optional[str] = None) -> dict:
        """Find footprint classes (the hub's Find › Footprints tab, the Footprints panel's Find classes).

        Args:
            scope: ``"view"`` (the browser's view, default), ``"peaks"`` (the selected peaks' span) or ``"region"``
                (with ``chrom``/``start``/``end`` or ``region="chr:start-end"``; giving coordinates implies it).
                Matched windows (a BED's windows) run in the browser and are refused here.
            stringency: The lattice recaller's class-discovery stringency (k-means prediction strength, 0.5 to
                0.95; lower finds more, finer classes). None: FiberHMM's default (0.90).
            engine: ``"lattice_recaller"`` (default) or the deprecated ``"staged_native_families"``.
            datasets: Dataset ids (default: every open dataset).
            parameters: Other FiberHMM consensus parameters by group (``{"compute": {"cores": 4}}``; the groups
                and names of ``/api/footprint/consensus/schema``); the panel's fixed settings for the engine still apply.
            wait: Return the finished run (polling); otherwise the queued run. A run that ends in an error is
                returned too: check ``job["status"]`` (``get_classes()`` would otherwise read an older run).
            ddda_cpg_mask: The DddA CpG mask: ``"off"`` (consensus ``input.ddda_m5c_correction=False``, as
                fiberhmm-call --no-use-m5c; for organisms without CpG methylation, such as Drosophila), or a policy,
                ``"unmethylated-only"`` / ``"methylated-only"`` (``input.ddda_cpg_mask_policy`` with
                ``input.use_m5c="on"``, FiberHMM 3.3 or newer; refused by FiberHMM 3.2.2 with that reason, as
                HubRequestError). None: FiberHMM's default (3.3: off for BAMs called with --no-use-m5c).

        Returns the run (``job_id``, ``status``, ``summary`` per dataset). Read its classes with :meth:`get_classes`.
        One run at a time per session, as in the browser.
        """
        if engine not in self.HUB_CLASS_ENGINES:
            raise ValueError(f"engine must be one of {', '.join(self.HUB_CLASS_ENGINES)}")
        ids = self._hub_datasets(datasets)
        where = self._hub_region(scope, chrom, start, end, region)
        given = {str(g): dict(v) for g, v in (parameters or {}).items() if isinstance(v, dict)}
        cpg = self._cpg_mask(ddda_cpg_mask)
        if cpg == "off":  # every FiberHMM's consensus: DddA CpG-aware scoring off (as fiberhmm-call --no-use-m5c)
            given["input"] = {**given.get("input", {}), "ddda_m5c_correction": False}
        elif cpg is not None:
            # use_m5c on: a policy is explicit, never the 'off' inherited from BAMs called with --no-use-m5c.
            given["input"] = {**given.get("input", {}), "ddda_cpg_mask_policy": cpg, "use_m5c": "on"}
        explicit = [f"{g}.{n}" for g, v in given.items() for n in v] + ["cr.engine"]
        params = {g: dict(v) for g, v in given.items()}
        # The panel's preset for the engine (FamilyStages.tsx recallerPreset / stagedPreset): the engine on, native
        # replay kept as set (default on), NFR-length 0, rescue / split / comparability off. The server fills the rest
        # (FiberHMM's automatic_parameters: SR and XCR follow the data, compute follows the machine).
        params["cr"] = {**params.get("cr", {}), "engine": engine, "enabled": True}
        params["input"] = {**params.get("input", {}), "correct_native": params.get("input", {}).get("correct_native", True),
                           "minimum_nfr_length": 0}
        for group in ("rescue", "split", "comparability"):
            params[group] = {**params.get(group, {}), "enabled": False}
        if stringency is not None:
            if engine != "lattice_recaller":
                raise ValueError("stringency is the lattice recaller's; the staged engine's assignment stringency is a "
                                 "display setting of a finished run")
            s = float(stringency)
            if not 0 < s < 1:
                raise ValueError("stringency is between 0 and 1 (the browser offers 0.50 to 0.95)")
            params["recaller"] = {**params.get("recaller", {}), "stringency": s}
            explicit.append("recaller.stringency")
        if engine == "staged_native_families":
            params["families"] = {**params.get("families", {})}
            params["families"].setdefault("stop_after", "resolved")
        body = dict(dataset_ids=ids, chrom=where["chrom"], start=where["start"], end=where["end"], parameters=params,
                    explicit_parameters=sorted(set(explicit)), region_source=where["region_source"],
                    region_label=where["region_label"])
        job = self._hub_request("post", "/api/footprint/consensus/jobs", body)
        self._hub_class_job = job.get("job_id")
        if not wait:
            return job
        return self._hub_wait(f"/api/footprint/consensus/jobs/{job['job_id']}", job, timeout=timeout,
                              poll_interval=poll_interval, what="Find classes run")

    def list_class_runs(self) -> dict:
        """The session's Find classes runs: ``{"active_job", "jobs": [...]}`` (newest last)."""
        return self._hub_request("get", "/api/footprint/consensus/jobs")

    def _class_job_id(self, job_id: Optional[str]) -> str:
        if job_id:
            return str(job_id)
        listing = self.list_class_runs() or {}
        if listing.get("active_job"):
            return str(listing["active_job"])
        done = [j for j in listing.get("jobs") or [] if j.get("status") == "complete"]
        if not done:
            raise ValueError("No finished Find classes run in this session: run find_classes() first")
        return str(max(done, key=lambda j: j.get("created_at") or 0)["job_id"])

    def get_classes(self, job_id: Optional[str] = None) -> List[dict]:
        """The classes of a Find classes run (default: the run the browser shows, else the newest finished one).

        A lattice-recaller run gives the Footprints class table's rows (``browser/services/class_table.py``, the
        browser's own table ported): per class its ``name`` ("Class 025"), ``family`` (the class id), ``start`` /
        ``end`` / ``bp``, ``datasets``, ``channels`` (per dataset × strand: prevalence tiers, support, resolution,
        molecules), ``pooled`` prevalence per dataset (Wilson lower bound), discrepancy ``flags`` and ``refs``: the
        feature refs (one per dataset) that :meth:`get_combinations` and :meth:`run_differential` take. A staged
        run gives each class's id, span, datasets and refs.
        """
        jid = self._class_job_id(job_id)
        catalog = self._hub_request("get", f"/api/footprint/consensus/jobs/{jid}/catalog")
        table = self._hub_twin("class_table")
        labels = {str(d.get("id")): str(d.get("label") or d.get("id")) for d in self.get_datasets()}
        if table.is_recaller_catalog(catalog):
            return table.class_table(catalog, labels, jid)["rows"]
        chrom = (catalog.get("region") or {}).get("chrom")
        rows: Dict[str, dict] = {}
        for ds, entry in (catalog.get("datasets") or {}).items():
            for fam in entry.get("catalog") or []:
                fid = str(fam.get("family"))
                row = rows.setdefault(fid, dict(family=fid, name=table.class_label(fid), start=fam.get("consensus_start"),
                                                end=fam.get("consensus_end"), datasets=[], refs=[]))
                row["datasets"].append(ds)
                row["refs"].append(dict(kind="fp-class", source=jid, id=fid, dataset_id=ds, label=row["name"], chrom=chrom,
                                        start=row["start"], end=row["end"]))
        return sorted(rows.values(), key=lambda r: (r["start"] if r["start"] is not None else 0, r["family"]))

    def export_classes_tsv(self, path: str, job_id: Optional[str] = None) -> str:
        """Write a Find classes run's class table as TSV (the Footprints panel's Export TSV: one row per class and
        channel, the three prevalence tiers, support, resolution and flags; ``# analysed: …`` header lines). A
        staged run writes class, class_id, dataset, start, end, bp. Returns ``path``."""
        jid = self._class_job_id(job_id)
        catalog = self._hub_request("get", f"/api/footprint/consensus/jobs/{jid}/catalog")
        table = self._hub_twin("class_table")
        labels = {str(d.get("id")): str(d.get("label") or d.get("id")) for d in self.get_datasets()}
        region = catalog.get("region") or {}
        notes = [f"analysed: {region.get('chrom')}:{int(region.get('start') or 0):,}-{int(region.get('end') or 0):,}",
                 f"run: {jid}"]
        if table.is_recaller_catalog(catalog):
            channels = table.recaller_channels(catalog, labels)
            rows = table.recaller_class_rows(catalog)
            text = table.format_recaller_table_tsv(rows, channels, None, notes)
        else:
            lines = [f"# {n}" for n in notes] + ["\t".join(("class", "class_id", "dataset", "start", "end", "bp"))]
            for row in self.get_classes(jid):
                for ds in row["datasets"]:
                    s, e = row.get("start"), row.get("end")
                    bp = table.js_round(e - s) if s is not None and e is not None else ""
                    lines.append("\t".join(table.js_string(v) for v in (row["name"], row["family"], ds, s, e, bp)))
            text = "\n".join(lines) + "\n"
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def get_class_reads(self, class_id: str, dataset_id: str, job_id: Optional[str] = None, strand: str = None,
                        tier: str = None) -> dict:
        """The reads of one class in one dataset (``read_ids``), as the class's Filter keeps them. ``tier``: what
        counts as the class (``"core"`` strict, ``"core+edge"``, ``"core+edge+loose"``); ``strand``: ``"CT"`` or
        ``"GA"`` for a DAF dataset."""
        params = {"dataset_id": str(dataset_id), "family_id": str(class_id)}
        if strand:
            params["strand"] = strand
        if tier:
            params["tier"] = tier
        return self._hub_request("get", f"/api/footprint/consensus/jobs/{self._class_job_id(job_id)}/state-reads", params=params)

    def cancel_class_run(self, job_id: Optional[str] = None) -> dict:
        """Cancel a Find classes run (default: the one this client started last)."""
        jid = job_id or getattr(self, "_hub_class_job", None)
        if not jid:
            raise ValueError("Give the run's job_id")
        return self._hub_request("delete", f"/api/footprint/consensus/jobs/{jid}")

    # ---------- Find NFR families (the NFR analysis pack) ----------

    def _require_nfr_pack(self) -> None:
        """Refuse with NfrPackUnavailable when the server has no NFR pack (its routes answer 404)."""
        if getattr(self, "_hub_nfr_pack", False):
            return
        try:
            self._hub_request("get", "/api/accessibility/schema")
        except HubRequestError as error:
            if error.status == 404:
                raise NfrPackUnavailable(self.NFR_PACK_MESSAGE) from None
            raise
        self._hub_nfr_pack = True

    def find_nfrs(self, scope: str = "view", *, datasets: Union[str, Sequence[str], None] = None, chrom: str = None,
                  start: int = None, end: int = None, region: str = None, nfr_regions: Optional[Sequence[Sequence[int]]] = None,
                  parameters: Optional[dict] = None, wait: bool = True, timeout: float = 3600,
                  poll_interval: float = 1.0) -> dict:
        """Find NFR families (the hub's Find › NFRs tab, the NFR panel's Find): NFRs, their variants and the
        co-accessibility of NFRs and classes, through FiberHMM's accessibility workflow.

        ``scope`` / coordinates as in :meth:`find_classes`. ``nfr_regions``: ``[[start, end], ...]`` to analyse
        given NFRs instead of detecting them. ``parameters``: the workflow's settings (``/api/accessibility/schema``
        defaults: ``stringency``, ``bootstrap``, ``min_fraction``, ...). BAM datasets with their assay set.

        Raises NfrPackUnavailable (a RuntimeError) when the server has no NFR pack.
        """
        self._require_nfr_pack()
        ids = self._hub_datasets(datasets)
        where = self._hub_region(scope, chrom, start, end, region)
        params = dict(parameters or {})
        if nfr_regions is not None:
            params["nfr_regions"] = [[int(a), int(b)] for a, b in nfr_regions]
        body = dict(dataset_ids=ids, chrom=where["chrom"], start=where["start"], end=where["end"], parameters=params,
                    region_source=where["region_source"], region_label=where["region_label"])
        job = self._hub_request("post", "/api/accessibility/jobs", body)
        self._hub_nfr_job = job.get("job_id")
        if not wait:
            return job
        return self._hub_wait(f"/api/accessibility/jobs/{job['job_id']}", job, timeout=timeout,
                              poll_interval=poll_interval, what="NFR run")

    def list_nfr_runs(self) -> List[dict]:
        """The session's NFR runs (without their results), oldest first."""
        self._require_nfr_pack()
        return list((self._hub_request("get", "/api/accessibility/jobs") or {}).get("jobs") or [])

    def _nfr_job(self, job_id: Optional[str]) -> dict:
        self._require_nfr_pack()
        if not job_id:
            done = [j for j in self.list_nfr_runs() if j.get("status") == "complete"]
            if not done:
                raise ValueError("No finished NFR run in this session: run find_nfrs() first")
            job_id = max(done, key=lambda j: j.get("created_at") or 0)["job_id"]
        job = self._hub_request("get", f"/api/accessibility/jobs/{job_id}")
        if job.get("status") != "complete" or not isinstance(job.get("result"), dict):
            raise ValueError(f"NFR run {job_id} is {job.get('status')}: {job.get('message') or 'no result'}")
        return job

    def get_nfrs(self, job_id: Optional[str] = None) -> List[dict]:
        """The NFRs of an NFR run (default: the newest finished one): each with its id, span, detection and
        ``variants`` (the families' widths, prevalence per dataset)."""
        return list(self._nfr_job(job_id)["result"].get("nfrs") or [])

    def get_nfr_pairs(self, job_id: Optional[str] = None) -> List[dict]:
        """The co-accessibility pairs of an NFR run: element ``a`` and ``b`` (NFR variants and, when joined, footprint
        classes), their kinds and the per-dataset association, as the NFR pair arcs draw them."""
        return list(self._nfr_job(job_id)["result"].get("pairs") or [])

    # ---------- Nucleosomes (regularity, geometries, patches) ----------

    def _nuc_read_policy(self) -> dict:
        policy = self.get_read_policy()
        return dict(include_duplicates=bool(policy.get("include_duplicates")), include_qcfail=bool(policy.get("include_qcfail")))

    def analyse_nucleosomes(self, analysis: Optional[str] = None, *, datasets: Union[str, Sequence[str], None] = None,
                            scope: str = "view", chrom: str = None, start: int = None, end: int = None, region: str = None,
                            parameters: Optional[dict] = None, workers: int = None, wait: bool = True,
                            timeout: float = 3600, poll_interval: float = 1.0) -> dict:
        """Analyse nucleosomes (the hub's Find › Nucleosomes tab, the panel's Analyse): calibrate once per dataset and
        decode the view's molecules, then read the results with :meth:`get_regularity`, :meth:`get_geometries` and
        :meth:`get_patches`.

        ``analysis`` names the analysis (default ``"current"``); several names keep several scopes, as the hub's
        Analysis picker does. ``parameters``: the nucleosome engine's settings (FiberHMM's defaults when None).
        Returns the job; :meth:`list_nuc_analyses` lists the analyses.
        """
        ids = self._hub_datasets(datasets)
        where = self._hub_region(scope, chrom, start, end, region)
        body: Dict[str, Any] = dict(datasets=ids, chrom=where["chrom"], start=where["start"], end=where["end"],
                                    **self._nuc_read_policy())
        if parameters:
            body["parameters"] = dict(parameters)
        if workers is not None:
            body["workers"] = int(workers)
        job = self._hub_request("post", "/api/nuc/jobs", body)
        name = str(analysis or "current")
        analyses = self.__dict__.setdefault("_hub_nuc_analyses", {})
        analyses[name] = dict(id=name, label=name if analysis else "Current analysis", job_id=job.get("job_id"),
                              config=dict(datasets=ids, chrom=where["chrom"], start=where["start"], end=where["end"],
                                          parameters=dict(parameters or {})))
        self._hub_nuc_active = name
        if not wait:
            return job
        return self._hub_wait(f"/api/nuc/jobs/{job['job_id']}", job, timeout=timeout, poll_interval=poll_interval,
                              what="Nucleosome analysis")

    def list_nuc_analyses(self) -> dict:
        """The nucleosome analyses: ``{"active", "analyses": [{"id", "label", "config", "job_id", "status"}]}``.

        Analyses this client started are listed first, by name, then the open browser's hub Nucleosomes tab analyses
        (its Analysis picker, 3.2: ``source: "browser"``, each with its ``set_id`` ``browser:nuc-geometry:<id>``, its
        ``settings`` and, for one migrated from a 3.1 panel, ``legacy_panel_id``; ``config`` is the view it
        analyses). Without either, the session's current analysis (its newest nucleosome job, whoever started it) is
        the one entry, ``id`` ``"current"``."""
        jobs = {j.get("job_id"): j for j in (self._hub_request("get", "/api/nuc/jobs") or {}).get("jobs") or []}
        local = getattr(self, "_hub_nuc_analyses", None) or {}
        mine = [dict(a, status=(jobs.get(a["job_id"]) or {}).get("status")) for a in local.values()]
        browser = (self._settings_snapshot().get("hub") or {}).get("nuc_analyses") or {}
        if browser.get("analyses"):
            live = [j for j in jobs.values() if j.get("status") not in ("cancelled", "cancelling", "error")]
            newest = max(live, key=lambda j: j.get("created_at") or 0) if live else None
            view = browser.get("view") or {}
            out = []
            for a in browser["analyses"]:
                settings = a.get("settings") or {}
                out.append(dict(id=a.get("id"), label=a.get("label") or a.get("id"), source="browser", set_id=a.get("set_id"),
                                settings=settings, **({"legacy_panel_id": a["legacy_panel_id"]} if a.get("legacy_panel_id") else {}),
                                job_id=(newest or {}).get("job_id"), status=(newest or {}).get("status"),
                                config=dict(datasets=list(browser.get("datasets") or []), chrom=view.get("chrom"),
                                            start=view.get("start"), end=view.get("end"),
                                            parameters=dict(settings.get("parameters") or {}))))
            # This client's own analyses come first (by name); the browser's follow (an id this client also used is
            # this client's).
            names = {a["id"] for a in mine}
            return dict(active=getattr(self, "_hub_nuc_active", None) if mine else browser.get("active"),
                        analyses=mine + [a for a in out if a["id"] not in names])
        if mine:
            return dict(active=getattr(self, "_hub_nuc_active", None), analyses=mine)
        if not jobs:
            return dict(active=None, analyses=[])
        live = [j for j in jobs.values() if j.get("status") not in ("cancelled", "cancelling", "error")] or list(jobs.values())
        job = max(live, key=lambda j: j.get("created_at") or 0)
        view = job.get("view") or {}
        entry = dict(id="current", label="Current analysis", job_id=job.get("job_id"), status=job.get("status"),
                     config=dict(datasets=[d.get("datasetId") for d in job.get("datasets") or []], chrom=view.get("chrom"),
                                 start=view.get("start"), end=view.get("end"), parameters={}))
        return dict(active="current", analyses=[entry])

    def _nuc_observations(self, analysis: Optional[str]) -> List[dict]:
        listing = self.list_nuc_analyses()
        name = analysis or listing.get("active")
        entry = next((a for a in listing.get("analyses") or [] if a["id"] == name), None)
        if entry is None:
            raise ValueError("No nucleosome analysis" + (f" named {name!r}" if name else "")
                             + ": run analyse_nucleosomes() first")
        cfg = entry["config"]
        labels = {str(d.get("id")): str(d.get("label") or d.get("id")) for d in self.get_datasets()}
        return [dict(obsId=f"py:{entry['id']}:{ds}", label=labels.get(ds, ds), datasetId=ds, kind="linear",
                     chrom=cfg["chrom"], start=int(cfg["start"]), end=int(cfg["end"])) for ds in cfg["datasets"]]

    def get_regularity(self, analysis: Optional[str] = None, *, parameters: Optional[dict] = None,
                       cohort: str = "overlapping", per_molecule: bool = False, adopt: bool = False) -> dict:
        """The Regularity view per dataset: the score distribution against the random-packing reference, the mean
        score along the region, local repeat length, score against m6A density, the m6A autocorrelation and a summary.

        ``parameters``: the regularity settings (None: the datasets' current ones). ``cohort``: ``"overlapping"``
        (default) or ``"spanning"`` molecules. ``adopt``: let these settings become the open browser's lane settings
        (default False: a script never changes what the browser draws). A 409 "Replaced by a newer analysis" means
        an Analyse of these datasets started meanwhile: ask again when it ends."""
        body: Dict[str, Any] = dict(observations=self._nuc_observations(analysis), cohort=cohort,
                                    spanning=cohort == "spanning", **self._nuc_read_policy())
        if parameters:
            body["parameters"] = dict(parameters)
        if per_molecule:
            body["per_molecule"] = True
        if not adopt:
            body["adopt"] = False
        return self._hub_request("post", "/api/nuc/regularity", body, timeout=1800)

    def _nuc_geometry_body(self, analysis, patch_params, regularity, reference, cohort, site, site_state, show, adopt) -> dict:
        if site_state not in ("nfr", "tf"):
            raise ValueError("site_state must be 'nfr' or 'tf'")
        if show not in ("patch", "low", "score"):
            raise ValueError("show must be 'patch', 'low' or 'score'")
        body: Dict[str, Any] = dict(observations=self._nuc_observations(analysis), patches=dict(patch_params or {}),
                                    cohort=cohort, spanning=cohort == "spanning", site_state=site_state, show=show,
                                    **self._nuc_read_policy())
        if regularity:
            body["regularity"] = dict(regularity)
        if reference:
            body["reference"] = dict(reference)
        if site is not None:
            body["site"] = int(site)
        if not adopt:
            body["adopt"] = False
        return body

    def get_geometries(self, analysis: Optional[str] = None, *, patch_params: Optional[dict] = None,
                       regularity: Optional[dict] = None, reference: Optional[dict] = None, cohort: str = "overlapping",
                       site: Optional[int] = None, site_state: str = "nfr", show: str = "patch", adopt: bool = False) -> dict:
        """Shared regularity-patch geometries (the Nucleosomes tab's geometries): ``geometries`` with per-dataset
        full / partial carrier shares, ``nested`` pairs, member ``stack``, carrier ``profiles``, read ``assignments``
        and, with ``site``, the association of carriage with the site's NFR or TF state (``site_state``).

        ``patch_params`` / ``regularity``: the patch and regularity settings; ``reference``: per dataset, a median
        or ``"scan:<scanId>"``. ``adopt`` as in :meth:`get_regularity`."""
        body = self._nuc_geometry_body(analysis, patch_params, regularity, reference, cohort, site, site_state, show, adopt)
        return self._hub_request("post", "/api/nuc/geometries", body, timeout=1800)

    def get_patches(self, analysis: Optional[str] = None, *, score: Optional[Sequence[dict]] = None, fdr: float = 0.05,
                    patch_params: Optional[dict] = None, regularity: Optional[dict] = None, cohort: str = "overlapping",
                    adopt: bool = False) -> dict:
        """Per-molecule regularity patches (the Nucleosomes tab's Patches view): ``nMolecules``, ``nPatches`` (and by
        kind), ``patchStats`` per dataset, the patch ``stack`` and, per dataset, each read's geometry group and the
        geometries it carries (``assignments``), from the same computation as :meth:`get_geometries`.

        ``score``: instead, score these patches (``[{key, type, chrom, start, end}]``, at most 500) in each dataset:
        fraction, the shift-within-read recurrence test and BH q-values at ``fdr`` (``/api/nuc/patches``)."""
        if score is not None:
            body = dict(observations=self._nuc_observations(analysis), patches=[dict(p) for p in score], fdr=float(fdr),
                        **self._nuc_read_policy())
            return self._hub_request("post", "/api/nuc/patches", body, timeout=1800)
        geo = self.get_geometries(analysis, patch_params=patch_params, regularity=regularity, cohort=cohort, adopt=adopt)
        return {k: geo[k] for k in self.NUC_PATCH_KEYS if k in geo}

    def get_spacing(self, analysis: Optional[str] = None) -> dict:
        """Per-dataset summaries of the analysis's stored outputs (``/api/nuc/summary``): nucleosome sizes, spacing
        (the repeat-length distribution, ``spacing.nrl``), segments and window metrics."""
        body = dict(observations=self._nuc_observations(analysis), **self._nuc_read_policy())
        return self._hub_request("post", "/api/nuc/summary", body, timeout=1800)

    # ---------- Compare: Combinations, Associate, Differential ----------

    @staticmethod
    def _hub_refs(classes) -> List[dict]:
        """Feature refs from classes: refs, :meth:`get_classes` rows (their ``refs``) or features with ``refs``."""
        if isinstance(classes, dict):
            classes = [classes]
        refs: List[dict] = []
        for c in classes or []:
            if not isinstance(c, dict):
                raise ValueError("Each class is a feature ref (kind, source, id, dataset_id) or a get_classes() row")
            if isinstance(c.get("refs"), list):
                refs.extend(dict(r) for r in c["refs"])
            else:
                refs.append(dict(c))
        for r in refs:
            if not r.get("kind") or not r.get("source") or not r.get("id"):
                raise ValueError(f"A feature ref needs kind, source and id: {r!r}")
            if "datasetId" in r and "dataset_id" not in r:
                r["dataset_id"] = r["datasetId"]
        return refs

    @staticmethod
    def _state_ref(r: dict) -> dict:
        """A ref as the states providers take it (frontend api/features.ts stateRefBody)."""
        out = dict(kind=r["kind"], source=r["source"], id=r["id"])
        hit = r.get("hub_hit") or r.get("hubHit")
        if isinstance(hit, dict) and hit.get("stateSpec"):   # as stateRefBody: scan hits are read by their ids
            out["hub_hit"] = hit
        ds = r.get("dataset_id") or r.get("datasetId")
        if ds and (r["kind"] in ("fp-class", "sv") or str(r["source"]).startswith("hub:")):
            out["dataset_id"] = ds
        return out

    def _spanning_view_body(self, params: Optional[dict] = None, view: Optional[dict] = None) -> dict:
        """``{"view": {chrom, start, end}}`` when Spanning reads only is on (``params["spanning"]``, else the client's
        read policy): the given view, else the client's region; ``{}`` otherwise. Hub requests whose class states keep
        the reads spanning the view (feature states, Differential, association) send it."""
        spanning = (params or {}).get("spanning")
        spanning = str(spanning).lower() == "true" if spanning is not None else bool(self.get_read_policy().get("spanning"))
        if not spanning:
            return {}
        if view is None:
            try:
                reg = self.get_region()
                view = {"chrom": reg["chrom"], "start": int(reg["start"]), "end": int(reg["end"])}
            except Exception:  # noqa: BLE001 - no region: no view (the run's region, as before)
                return {}
        return {"view": {"chrom": str(view["chrom"]), "start": int(view["start"]), "end": int(view["end"])}}

    def get_feature_states(self, classes, *, params: Optional[dict] = None, view: Optional[dict] = None) -> dict:
        """Per-read states of features (``/api/features/states``, batched): ``{features, by_dataset}`` with one
        character per ref and read, '1' has it, '0' spans it without it, '.' not callable. ``params``: query
        parameters sent with each request (the browser's read settings: ``signal_filters``, ``hide_uncalled``, as
        ``get_feature_selection()["states_query"]`` gives them). ``view``: ``{chrom, start, end}``, the view Spanning
        reads only spans (``get_feature_selection()["states_view"]``; else the client's region when its read policy
        has Spanning on)."""
        refs = self._hub_refs(classes)
        extra = self._spanning_view_body(params, view)
        n = len(refs)
        features: List[dict] = []
        by_dataset: Dict[str, Dict[str, List[str]]] = {}
        step = self.HUB_FEATURE_STATE_BATCH
        for i in range(0, n, step):
            part = self._hub_request("post", "/api/features/states",
                                     {"features": [self._state_ref(r) for r in refs[i:i + step]], **extra},
                                     **({"params": dict(params)} if params else {}), timeout=600)
            features.extend(part.get("features") or [])
            for ds, reads in (part.get("by_dataset") or {}).items():
                dst = by_dataset.setdefault(ds, {})
                for read, chars in reads.items():
                    row = dst.setdefault(read, ["."] * n)
                    for k, ch in enumerate(chars):
                        row[i + k] = ch
        return dict(features=features, by_dataset={ds: {r: "".join(c) for r, c in reads.items()} for ds, reads in by_dataset.items()})

    def _hidden_reads_arg(self, hidden_reads) -> dict:
        """``hidden_reads``: {dataset: [read ids]}, ``'browser'`` (the browser's Hide read,
        ``get_feature_selection()['hidden_reads']``) or None (none)."""
        if hidden_reads is None:
            return {}
        if isinstance(hidden_reads, str):
            if hidden_reads != "browser":
                raise ValueError("hidden_reads is {dataset: [read ids]} or 'browser'")
            hidden_reads = self.get_feature_selection().get("hidden_reads") or {}
        if not isinstance(hidden_reads, dict):
            raise ValueError("hidden_reads is {dataset: [read ids]} or 'browser'")
        return {str(k): [str(x) for x in v] for k, v in hidden_reads.items() if v}

    def get_combinations(self, classes, *, datasets: Union[str, Sequence[str], None] = None, states: Optional[dict] = None,
                         density: Optional[dict] = None, max_k: int = 6, not_covered: str = "separate",
                         density_match: str = "regularity", density_bins: int = 5, density_min_per_bin: int = 5,
                         hidden_reads=None) -> dict:
        """The hub's Combinations for these classes, computed by the Python twin of the browser engine
        (``browser/services/class_combinations.py``, pinned to it by a shared golden).

        Args:
            classes: Feature refs (``{kind, source, id, dataset_id}``) or :meth:`get_classes` rows; a footprint
                class in several datasets of one run is one class. (The browser's live selection is not read: pass
                the classes.)
            datasets: Dataset order (default: the browser's).
            states: The per-read states to use (default: fetched with :meth:`get_feature_states`, as the tab does).
            density: dataset -> read -> m6A per kb (default: fetched from ``/api/cluster_molecules`` over the
                classes' span when the shares are density matched; ``{}`` when that fails, as in the browser).
            max_k: Most classes (k classes make up to 2^k combinations; at most 8). More raises ValueError.
            not_covered: ``"separate"`` adds Cluster's "Not covered" group (``notCoveredGroup``) or ``"exclude"``.
            density_match: ``"regularity"`` (when a regularity geometry is among the classes), ``"always"`` or
                ``"off"``; ``density_bins`` / ``density_min_per_bin``: FiberHMM's density-matched share rule.
            hidden_reads: {dataset: [read ids]} left out, as Hide read leaves them out of the tab, or ``'browser'``
                (the browser's, ``get_feature_selection()['hidden_reads']``); default none.

        Returns ``{columns, datasets, rows: [{key, label, perDataset: {ds: {count, fraction, matched?}}, total}],
        byDataset: {ds: {reads, callable, notCovered, uncalled, available, prevalence}}, matched, matchNote?,
        keyOf, classes, notCoveredGroup?}``.
        """
        twin = self._hub_twin("class_combinations")
        refs = self._hub_refs(classes)
        columns = twin.class_columns(refs)
        cap = twin.k_cap_message(len(columns), max(1, min(twin.MAX_K_LIMIT, int(max_k))))
        if cap:
            raise ValueError(cap)
        if states is None:
            states = self.get_feature_states(refs)
        hidden = self._hidden_reads_arg(hidden_reads)
        if hidden:
            states = self._hub_twin("class_combinations").without_hidden_reads(states, hidden)
        order = self._hub_datasets(datasets) if datasets is not None else [str(d.get("id")) for d in self.get_datasets()]
        present = [d for d in order if d in (states.get("by_dataset") or {})] + \
            [d for d in (states.get("by_dataset") or {}) if d not in order]
        if density is None and twin.wants_density_match(columns, density_match, len(present)) and len(present) > 1:
            density = self._combination_densities(refs, states, present)
        out = twin.combinations(refs, states, density, datasets=order, max_k=max_k, not_covered=not_covered,
                                density_match=density_match, density_bins=density_bins,
                                density_min_per_bin=density_min_per_bin)
        if twin.wants_density_match(columns, density_match, len(present)) and len(present) > 1 and not out.get("matched"):
            out["densityNote"] = "Density matching: no m6A densities for these reads."   # the tab's note
        return out

    def _combination_densities(self, refs: List[dict], states: dict, datasets: List[str]) -> dict:
        """m6A per kb of each read inside the classes' span (classSelect/pairwise.ts classWindow, 500 bp pad), from the
        cluster map's molecule summaries; {} when unavailable, as the tab does."""
        spans = [r for r in refs if r.get("start") is not None and r.get("end") is not None]
        chrom = next((r.get("chrom") for r in refs if r.get("chrom")), None) or (self.get_region() or {}).get("chrom")
        if not spans or not chrom:
            return {}
        lo = max(0, min(int(math.floor(r["start"])) for r in spans) - 500)
        hi = int(math.ceil(max(r["end"] for r in spans))) + 500
        assignments = {ds: {name: 0 for name in (states.get("by_dataset") or {}).get(ds, {})} for ds in datasets}
        try:
            res = self._hub_request("post", "/api/cluster_molecules",
                                    {"dataset_ids": datasets, "sample_seed": None, "cluster_assignments": assignments},
                                    params={"chrom": chrom, "start": lo, "end": hi, "spanning": "false"}, timeout=600)
        except Exception:  # noqa: BLE001 - the tab shows "no m6A densities" rather than failing
            return {}
        molecules = (res or {}).get("molecules") or {}
        return {ds: {r: (m or {}).get("m6a_per_kb") for r, m in (molecules.get(ds) or {}).items()} for ds in datasets}

    def get_association_modes(self) -> dict:
        """The association modes (M1 same molecules, M2 state-conditioned measure, M3 within-molecule rate, M4 overlap
        and distance), their questions, units and defaults."""
        return self._hub_request("get", "/api/hub/assoc/modes")

    def run_association(self, pairs, mode: str = "M1", *, response: Optional[dict] = None, group: Optional[dict] = None,
                        scope: Optional[dict] = None, datasets: Union[str, Sequence[str], None] = None,
                        options: Optional[dict] = None, label: str = None, wait: bool = True, timeout: float = 3600,
                        poll_interval: float = 1.0, hidden_reads=None) -> Union[dict, List[dict]]:
        """Run the hub's Associate (FiberHMM's assoc) on pairs of feature sets.

        Args:
            pairs: One pair ``(a, b)`` or ``{"a": ..., "b": ...}``, or a list of them; ``a`` alone (a set ref, or
                ``(a,)``) for M2. A set ref is ``{"kind": "scan", "setId": ...}`` (a scan's set) or an inline set
                ``{"kind": "inline", "setId", "typeId", "label", "hits": [...], "coverage": [[chrom, start, end]]}``.
            mode: ``"M1"`` (default) … ``"M4"`` (:meth:`get_association_modes`).
            response: M2's response (``{"kind": "phasing"}`` or ``{"kind": "scalar", ...}``).
            group: ``{"kind": "dataset" | "haplotype" | "cluster"}`` for the interaction test.
            scope: Where (default ``{"kind": "view"}``); datasets: dataset ids (default: the browser's).
            options: ``maxDistance``, ``test``, ``nPerm``, ``nBoot``, ``seed``, ... (FiberHMM's defaults).
            wait: Wait for each run. The server runs one association at a time, so several pairs need ``wait``.
            hidden_reads: {dataset: [read ids]} no molecule of which is read, as Hide read leaves them out of the tab,
                or ``'browser'`` (the browser's, ``get_feature_selection()['hidden_reads']``, what the tab's
                Associate sends); default none.

        Returns the finished run (or the queued one), or a list of them for a list of pairs.
        """
        if mode not in ("M1", "M2", "M3", "M4"):
            raise ValueError("mode must be one of M1, M2, M3, M4")

        def norm(p):
            if isinstance(p, dict) and "a" in p:
                return p["a"], p.get("b")
            if isinstance(p, dict):
                return p, None
            if isinstance(p, (tuple, list)) and 1 <= len(p) <= 2 and all(isinstance(x, dict) or x is None for x in p):
                return p[0], (p[1] if len(p) > 1 else None)
            raise ValueError("A pair is (a, b), {'a': ..., 'b': ...} or a single set ref")
        single = isinstance(pairs, (dict, tuple))
        plan = [norm(pairs)] if single else [norm(p) for p in pairs]
        if not plan:
            raise ValueError("Give at least one pair")
        if len(plan) > 1 and not wait:
            raise ValueError("The server runs one association at a time: several pairs need wait=True")
        ids = self._hub_datasets(datasets) if datasets is not None else None
        hidden = self._hidden_reads_arg(hidden_reads)
        out = []
        for a, b in plan:
            if mode in ("M1", "M4") and b is None:
                raise ValueError(f"{mode} needs feature B for every pair")
            body: Dict[str, Any] = {"mode": mode, "a": dict(a)}
            for key, value in (("b", b), ("response", response), ("group", group), ("scope", scope), ("options", options)):
                if value is not None:
                    body[key] = dict(value)
            if ids is not None:
                body["datasets"] = ids
            if label:
                body["label"] = str(label)
            body.update(self._spanning_view_body())     # (Spanning reads only: the view its class states keep)
            if hidden:
                body["hidden_reads"] = hidden           # (no molecule of a hidden read: merge audit 63 Codex r2 #5)
            job = self._hub_request("post", "/api/hub/assoc/jobs", body)
            if wait:
                job = self._hub_wait(f"/api/hub/assoc/jobs/{job['job_id']}", job, timeout=timeout,
                                     poll_interval=poll_interval, what="Association run")
            out.append(job)
        return out[0] if single else out

    def get_association_runs(self) -> List[dict]:
        """The session's association runs (definition, status and, when done, the result), oldest first."""
        return list((self._hub_request("get", "/api/hub/assoc/jobs") or {}).get("jobs") or [])

    def get_association_run(self, job_id: str) -> dict:
        """One association run with its result."""
        return self._hub_request("get", f"/api/hub/assoc/jobs/{job_id}")

    def cancel_association(self, job_id: str) -> dict:
        """Cancel an association run."""
        return self._hub_request("delete", f"/api/hub/assoc/jobs/{job_id}")

    def run_differential(self, a, b, features, *, test: str = "fisher", density_match: bool = False,
                         density_bins: int = 5, replicate_aware: bool = False, min_reads: int = 5,
                         hidden_reads=None) -> dict:
        """Differential features between two groups of reads (the hub's Differential): per feature a per-read test of
        A against B (Fisher or chi-squared, or CMH over m6A-density bins and replicates), effect sizes with 95%
        intervals and BH q-values.

        Args:
            a, b: A dataset id, a list of dataset ids, or ``{"label", "datasets", "reads": {ds: [read names]}}``
                (reads: those reads only, e.g. a cluster).
            features: :meth:`get_classes` rows, feature refs (a footprint class's refs in several datasets are one
                feature) or ready features ``{key, label, chrom, start, end, refs}``.
            test: ``"fisher"`` (default) or ``"chi2"``; ``density_match`` / ``density_bins``: stratify by m6A per kb;
                ``replicate_aware``: pair A's i-th dataset with B's i-th; ``min_reads``: per side.
            hidden_reads: {dataset: [read ids]} left out of both groups, or ``'browser'`` (the browser's Hide read, as
                its Differential sends them); default none.

        Returns ``{rows, groups, test, density, ...}`` as the browser's Differential gets it.
        """
        if test not in ("fisher", "chi2"):
            raise ValueError("test must be 'fisher' or 'chi2'")

        def side(x, name):
            if isinstance(x, str):
                return {"label": x, "datasets": [x]}
            if isinstance(x, dict):
                if not x.get("datasets"):
                    raise ValueError(f"Group {name} needs datasets")
                return {**x, "datasets": [str(d) for d in x["datasets"]], "label": x.get("label") or name}
            ds = [str(d) for d in x]
            if not ds:
                raise ValueError(f"Group {name} needs datasets")
            return {"label": " + ".join(ds), "datasets": ds}
        twin = self._hub_twin("class_combinations")
        feats: List[dict] = []
        bare: List[dict] = []
        for f in ([features] if isinstance(features, dict) else list(features or [])):
            if isinstance(f, dict) and isinstance(f.get("refs"), list) and f.get("refs"):
                refs = self._hub_refs([f])
                feats.append(dict(key=f.get("key") or twin.class_key(refs[0]), label=f.get("label") or f.get("name") or refs[0]["id"],
                                  chrom=f.get("chrom", refs[0].get("chrom")), start=f.get("start", refs[0].get("start")),
                                  end=f.get("end", refs[0].get("end")), refs=[self._state_ref(r) for r in refs]))
            else:
                bare.extend(self._hub_refs([f]))
        for col in twin.class_columns(bare):
            r0 = col["refs"][0]
            feats.append(dict(key=col["key"], label=col["label"], chrom=r0.get("chrom"), start=r0.get("start"),
                              end=r0.get("end"), refs=[self._state_ref(r) for r in col["refs"]]))
        if not feats:
            raise ValueError("Give features: get_classes() rows or feature refs")
        body = {"features": feats, "groups": {"A": side(a, "A"), "B": side(b, "B")}, "test": test,
                "density_match": bool(density_match), "density_bins": int(density_bins),
                "replicate_aware": bool(replicate_aware), "min_reads": int(min_reads)}
        hidden = self._hidden_reads_arg(hidden_reads)
        if hidden:
            body["hidden_reads"] = hidden
        body.update(self._spanning_view_body())     # (Spanning reads only: the view its class states keep)
        return self._hub_request("post", "/api/plots/differential", body, timeout=3600)

    # ---------- Selection (one selection: the class tracks, the toolbar, the tray and the hub share it) ----------

    @staticmethod
    def _selection_items(refs) -> List[dict]:
        """Feature refs or hub hits as the browser takes them (snake_case keys; camelCase accepted)."""
        if isinstance(refs, dict):
            refs = [refs]
        out: List[dict] = []
        for r in refs or []:
            if not isinstance(r, dict):
                raise ValueError("Each item is a feature ref (kind, source, id), a get_classes() row or a hub hit (set_id, hit_id)")
            if isinstance(r.get("refs"), list):          # a get_classes() row
                out.extend(BrowserClient._selection_items(r["refs"]))
                continue
            if isinstance(r.get("hit"), dict) and (r.get("setId") or r.get("set_id")):   # a query_hits() row
                hit = dict(r["hit"])
                out.append({**hit, "set_id": r.get("set_id") or r.get("setId"), "hit_id": hit.get("hitId") or hit.get("hit_id")})
                continue
            item = dict(r)
            for camel, snake in (("datasetId", "dataset_id"), ("hubHit", "hub_hit"), ("setId", "set_id"), ("hitId", "hit_id")):
                if camel in item and snake not in item:
                    item[snake] = item.pop(camel)
            if item.get("set_id") and item.get("hit_id"):
                out.append(item)
            elif item.get("kind") and item.get("source") and item.get("id"):
                out.append(item)
            else:
                raise ValueError(f"A feature ref needs kind, source and id; a hub hit needs set_id and hit_id: {r!r}")
        if len(out) > 500:
            raise ValueError("Select at most 500 refs at a time")
        return out

    def select_classes(self, refs, *, mode: str = "replace") -> dict:
        """Select classes and hits in the open browser: the one selection the class tracks, the toolbar's Cluster,
        Sort and Filter, the selection tray and the Feature hub share (kept with the session).

        ``refs``: feature refs (``{kind, source, id, dataset_id}``, e.g. :meth:`get_feature_selection` ``refs`` or
        :meth:`get_classes` rows), or hub hits: :meth:`query_hits` rows or dicts with ``set_id`` and ``hit_id``. The
        browser finds a hub hit among the sets it lists (Find classes, NFRs, peaks, scans, ...); one it does not
        list is counted in ``get_feature_selection()["unresolved"]``. ``mode``: ``"replace"`` (default), ``"add"``
        or ``"remove"``. Hits without per-read states are selected but not combinable (left out of Cluster, Sort,
        Filter and Combinations, as the tray says)."""
        if mode not in ("replace", "add", "remove"):
            raise ValueError("mode is 'replace', 'add' or 'remove'")
        return self._post("/api/jupyter/settings", {"feature_selection": {"mode": mode, "refs": self._selection_items(refs)}})

    def get_feature_selection(self) -> dict:
        """The open browser's class / hit selection (the read selection is :meth:`get_selection`).

        Returns ``refs`` (feature refs; a hub hit's carries ``hub_hit``: pass them back to :meth:`select_classes`),
        ``classes`` (the combinable classes in view: ``short``, ``label``, ``kind``, ``type_id``, ``refs``: their
        refs, so ``get_combinations(sel["classes"])`` counts what the browser's Combinations does),
        ``hits`` (the hub's view: ``set_id``, ``hit_id``, ``type_id``, ``label``, ``chrom``, ``start``, ``end``,
        ``has_states``), ``not_here``, ``not_combinable``, ``peaks`` (selected peaks, kept apart),
        ``unresolved`` (hub hits the last :meth:`select_classes` could not find), ``params`` (the class selection's
        ``max_k`` and ``not_covered``), ``states_query`` (the read settings the browser's states requests carry) and
        ``states_policy`` / ``states_conflict_options`` (the Variants evidence policy and SV conflict rules its states
        requests put in variant refs' stateSpec; None under ``?variants_classic=1``);
        ``quantify(comparison="selection")`` without classes uses both, so it computes what the browser does."""
        sel = (self._settings_snapshot().get("hub") or {}).get("selection")
        empty = {"refs": [], "classes": [], "hits": [], "not_here": 0, "not_combinable": 0, "peaks": 0, "unresolved": 0}
        return {**empty, **dict(sel)} if isinstance(sel, dict) else empty

    def clear_feature_selection(self) -> dict:
        """Clear the open browser's class / hit selection (selected peaks are kept; they are a selection of their
        own)."""
        return self._post("/api/jupyter/settings", {"feature_selection": {"mode": "replace", "refs": []}})

    # ---------- Quantify ----------

    def _quant_refusals(self, spec: dict, hits=None, windows=None) -> None:
        comparison = spec.get("comparison")
        if (spec.get("bounds") == "hits" or hits is not None) and windows:
            raise ValueError(self.QUANT_HITS_WITH_WINDOWS_MESSAGE)
        if spec.get("bounds") is not None and spec.get("bounds") not in self.QUANT_BOUNDS:
            raise ValueError(f"bounds must be one of {', '.join(self.QUANT_BOUNDS)}")
        if comparison is not None and comparison not in self.QUANT_COMPUTED_COMPARISONS:
            raise ValueError(f"comparison must be one of {', '.join(self.QUANT_COMPUTED_COMPARISONS)}")

    def quantify(self, spec: Optional[dict] = None, *, bounds: Optional[dict] = None, windows: Optional[Sequence[dict]] = None,
                 hits: Optional[Sequence[dict]] = None, out_tsv: Optional[str] = None, load_session: bool = False,
                 min_footprints: Optional[int] = None, **fields) -> dict:
        """Quantify: the table the Quantify card or hub tab gives for a spec, computed with the card's engine's Python
        twin (``services/window_quant.py``) — the entry point for :meth:`quantify_window`.

        ``spec``: a QuantSpec (``get_window_quant()["spec"]``, a session's ``frontend.windowQuant.spec``) with
        ``fields`` over it (snake_case or camelCase): ``measures``, ``comparison`` (``clusters``, ``datasets``,
        ``clusters-datasets``, ``pools``, ``selection``), ``bounds``, ``value``, ``stat``, ``seed``, ... ``bounds``,
        ``windows``, ``out_tsv``, ``load_session``: as in :meth:`quantify_window`.

        ``hits``: quantify over these hits instead of a window (``bounds="hits"``): ``[{"chrom", "start", "end",
        "id"?, "label"?}, ...]``, :meth:`get_feature_selection` ``refs`` or :meth:`query_hits` rows. Each read-hit pair
        is one unit (``hit_union=True``: each read once over the hits it covers); hits in the view read the panels'
        own reads, and when any hit is outside the view every hit reads a fresh seeded sample of its own locus (exact
        bp). One hit gives exactly that window's table. ``bounds="hits"`` without ``hits`` uses the view's selection.
        Not on a meta-locus (its read-site pairs are already units: quantify the sites).

        The reply is a dict (``result``, ``tsv``, ``header``, ...); its ``figure()`` raises NotImplementedError: the
        bars are drawn by the browser's card, so plot the table or export the card.

        ``comparison="selection"`` (Quantify by selection, the hub's Quantify tab): groups are the combinations of the
        selected classes over the reads callable for every one of them (the Combinations denominator), per dataset;
        computed by the tab engine's twin (``services/window_quant_selection.py``) from :meth:`get_feature_states`.
        Extra fields: ``classes`` (default: the browser's selection, ``get_feature_selection()["classes"]``),
        ``selection_group_by`` (default: the first class, carriers vs non-carriers; ``["*"]``: every combination;
        class short names or keys), ``not_covered`` (``"separate"`` | ``"exclude"``), ``max_k`` (6), ``states``,
        ``datasets``; with the browser's selection, ``not_covered``, ``max_k`` and the states request's read settings
        default to the browser's (``get_feature_selection()["params"]``, ``["states_query"]``). Measures are the selected classes' shares (short names or ``sel:<class key>``; default the
        classes not grouped on); layer measures by selection are refused with a message (the browser computes them).
        With the browser's selection, variant refs (SVs, SNPs, lift differences, graph variants) are read under the
        browser's Variants evidence policy and SV conflict rules (``get_feature_selection()["states_policy"]``, as
        its states requests carry them); ``variant_policy`` / ``conflict_options`` fields set them for any classes.
        Returns ``{result, tsv, header, groups, counts, measures, plan, comparison}``.

        ``min_footprints``: Min footprints, as in :meth:`quantify_window` (-1: "All reads, including uncalled"); for
        ``comparison="selection"`` it rides on the states request. Also read from ``spec`` / ``fields``
        (``min_footprints`` or ``minFootprints``), never dropped.

        Refused with ``NotImplementedError``, saying what works instead: ``comparison="selection"`` together with
        selected hits (the browser's hub Quantify tab computes that).
        """
        q = dict(spec or {})
        # Min footprints from the spec and from the keywords, each read before they merge (an alias in one never hides
        # a different value in the other).
        min_footprints = self._quant_min_footprints(q, self._quant_min_footprints(dict(fields), min_footprints))
        q.update({k: v for k, v in fields.items() if k not in ("min_footprints", "minFootprints")})
        if q.get("comparison") == "selection":
            if q.get("bounds") == "hits" or hits is not None:
                raise NotImplementedError(self.QUANT_SELECTION_HITS_MESSAGE)
            if windows:
                raise ValueError("Quantify by selection has no windows here: the classes' shares are per read.")
            reply = self._quantify_selection(q, out_tsv=out_tsv, min_footprints=min_footprints)
            return QuantifyResult(reply, self.QUANT_FIGURE_MESSAGE)
        self._quant_refusals(q, hits, windows)
        reply = self.quantify_window(bounds=bounds, spec=q, out_tsv=out_tsv, load_session=load_session, windows=windows,
                                     **({"hits": hits} if hits is not None else {}),
                                     **({"min_footprints": min_footprints} if min_footprints is not None else {}))
        return QuantifyResult(reply, self.QUANT_FIGURE_MESSAGE) if isinstance(reply, dict) else reply

    @staticmethod
    def _quant_min_footprints(q: dict, min_footprints: Optional[int]) -> Optional[int]:
        """Min footprints given in a QuantSpec dict (``min_footprints`` / ``minFootprints``) is a read filter, not a
        QuantSpec field (the server would drop it): take it out of ``q``. An explicit argument wins; two different
        values are refused rather than one silently used."""
        found = [q.pop(k) for k in ("min_footprints", "minFootprints") if k in q]
        values = {int(v) for v in found if v is not None}
        if min_footprints is not None:
            values.discard(int(min_footprints))
            if values:
                raise ValueError(f"min_footprints={int(min_footprints)} and the spec's {sorted(values)[0]} differ: give one")
            return int(min_footprints)
        if len(values) > 1:
            raise ValueError(f"The spec gives two Min footprints ({', '.join(map(str, sorted(values)))}): give one")
        return values.pop() if values else None

    def _quantify_selection(self, q: dict, out_tsv: Optional[str] = None, min_footprints: Optional[int] = None) -> dict:
        """quantify(comparison='selection'): the hub Quantify tab's table for the selected classes, computed by the
        twin of its engine (``browser/services/window_quant_selection.py``) on the classes' per-read states."""
        import importlib
        import os
        import sys
        browser_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser")
        if browser_dir not in sys.path:
            sys.path.append(browser_dir)   # the twin is services.window_quant_selection (numpy, the window-quant twin)
        ws = importlib.import_module("services.window_quant_selection")
        wq = importlib.import_module("services.window_quant")
        q = {self.SNAKE_QUANT.get(k, k): v for k, v in q.items()}
        classes = q.pop("classes", None)
        states = q.pop("states", None)
        order = q.pop("datasets", None)
        max_k = q.pop("maxK", None)
        not_covered = q.pop("notCovered", None)
        variant_policy = q.pop("variant_policy", None)
        conflicts = q.pop("conflict_options", None)
        sel = None
        measures = q.get("measures")
        if isinstance(measures, str):
            q["measures"] = [measures]
        query = None
        hidden = None
        view = None
        if classes is None:
            # The browser's selection, with the browser's inputs: its class-selection parameters (k cap, Not covered;
            # a value given here wins) and the read settings its states request carries.
            sel = self.get_feature_selection()
            classes = sel.get("classes") or []
            if not classes:
                raise ValueError("Quantify by selection: no classes selected in the browser. Select some "
                                 "(select_classes) or pass classes=[...] (get_classes() rows or feature refs).")
            params = sel.get("params") if isinstance(sel.get("params"), dict) else {}
            max_k = params.get("max_k") if max_k is None else max_k
            not_covered = params.get("not_covered") if not_covered is None else not_covered
            query = sel.get("states_query") if isinstance(sel.get("states_query"), dict) else None
            hidden = sel.get("hidden_reads") if isinstance(sel.get("hidden_reads"), dict) else None
            view = sel.get("states_view") if isinstance(sel.get("states_view"), dict) else None
        max_k = int(max_k if max_k is not None else 6)
        not_covered = not_covered if not_covered is not None else "separate"
        if not_covered not in ("separate", "exclude"):
            raise ValueError("not_covered is 'separate' or 'exclude'")
        refs = self._hub_refs(classes)
        if states is not None and min_footprints is not None:
            raise ValueError("quantify(comparison='selection'): give states or min_footprints, not both (supplied states "
                             "were read under their own read filters, which Min footprints cannot change)")
        # (and with its SNP read filters: native SNP states read alleles with them, Codex r2 HIGH 1)
        snp_params = sel.get("states_snp_params") if sel is not None else None
        if variant_policy is None and sel is not None:
            # The browser reads variant refs' states under its Variants policy (3.2.1): so does the replay.
            variant_policy = sel.get("states_policy")
            conflicts = conflicts if conflicts is not None else sel.get("states_conflict_options")
        refs = self._with_variant_policy(refs, variant_policy, conflicts, snp_params)
        if states is None:
            if min_footprints is not None:
                # The call's Min footprints decides the uncalled rule too (-1: All reads, including uncalled), over the
                # browser's states request and the client's read policy (the call's params win in _hub_request).
                query = {**(query or {}), "min_footprints": int(min_footprints),
                         "hide_uncalled": "false" if int(min_footprints) < 0 else "true"}
            states = self.get_feature_states(refs, params=query, **({"view": view} if view else {}))
            # The reads hidden with Hide read in the browser's panels are left out, as its Quantify does.
            states = ws.without_hidden_reads(states, hidden)
        names = {str(d.get("id")): d.get("label") or str(d.get("id")) for d in self.get_datasets()}
        ids = self._hub_datasets(order) if order is not None else list(names)
        ids += [d for d in (states.get("by_dataset") or {}) if d not in ids]
        datasets = [{"id": d, "label": names.get(d, d)} for d in ids]
        out = ws.quantify_selection(refs, states, datasets, q, group_by=q.get("selectionGroupBy"), not_covered=not_covered,
                                    max_k=max_k, measures=q.get("measures") or None)
        header = [f"Quantify by selection: {', '.join(out['plan']['classes'])}; groups from "
                  + ("every combination" if out["plan"]["mode"] == "every" else
                     " · ".join(out["plan"]["classes"][i] for i in out["plan"]["groupIdx"]) + (" carriers vs non-carriers" if len(out["plan"]["groupIdx"]) == 1 else ""))
                  + f"; not covered: {not_covered}"]
        tsv = wq.quant_tsv(out["result"], header)
        if out_tsv:
            with open(out_tsv, "w", encoding="utf-8") as handle:
                handle.write(tsv + "\n")
        return {**out, "tsv": tsv, "header": header, "comparison": "selection"}

    #: snake_case spellings quantify(comparison='selection') accepts.
    SNAKE_QUANT = {"selection_group_by": "selectionGroupBy", "max_k": "maxK", "not_covered": "notCovered",
                   "boot_seed": "bootSeed", "min_reads": "minReads"}

    # ---------- Find > State rules (3.2, HUB_32 P5b) ----------

    def _state_anchors(self, anchors, kinds=("tss",), region: Optional[dict] = None) -> List[dict]:
        """Anchors for state rules: a list of anchor dicts ({chrom, pos, strand, kind, label}), ``"genes"`` / ``"tss"``
        / ``"tes"`` / ``"tss+tes"`` (genes in the region from the loaded annotation), a list of gene names (those genes'
        TSS, or ``kinds``), or a path to a BED file of sites or a TSS/TES table (read by the server)."""
        sr = self._hub_twin("state_rules")  # the engine's anchor rules (anchors.ts twin)
        if isinstance(anchors, str) and anchors in ("genes", "tss", "tes", "tss+tes"):
            reg = region or self.get_region()
            ks = {"genes": list(kinds), "tss": ["tss"], "tes": ["tes"], "tss+tes": ["tss", "tes"]}[anchors]
            return sr.anchors_from_genes(self.get_genes(reg["chrom"], reg["start"], reg["end"]), ks)
        if isinstance(anchors, str):
            return self._hub_request("post", "/api/state_rules/anchors", {"path": anchors}).get("anchors") or []
        if isinstance(anchors, (list, tuple)) and anchors and all(isinstance(a, str) for a in anchors):
            reg = region or self.get_region()
            want = {a.strip() for a in anchors}
            genes = [g for g in self.get_genes(reg["chrom"], reg["start"], reg["end"]) if (g.get("name") or g.get("id")) in want]
            return sr.anchors_from_genes(genes, list(kinds))
        out = [sr.normalize_anchor(a) for a in (anchors or [])]
        return [a for a in out if a]

    def _state_rules_or_current(self, rules) -> dict:
        if rules is None:
            rules = (self.get_state_rules() or {}).get("rules")
        if rules is None:
            rules = self._hub_request("get", "/api/state_rules/default").get("rules")
        if isinstance(rules, str):
            rules = self._hub_request("post", "/api/state_rules/load", {"path": rules}).get("rules")
        return rules

    def get_state_rules(self) -> dict:
        """The open browser's State rules tab: ``rules`` (the rule set), ``anchor_mode``, ``kinds``, ``picked_genes``,
        ``bed_path``, ``table_path``, ``path`` (the rule-set file) and ``last_run`` (mode, anchors, datasets, when).
        ``{}`` before a browser has synced."""
        return dict((self.get_hub_state() or {}).get("state_rules") or {})

    def set_state_rules(self, rules=None, *, anchors: Optional[str] = None, kinds: Optional[Sequence[str]] = None,
                        genes: Optional[Sequence[str]] = None, bed: Optional[str] = None, table: Optional[str] = None,
                        path: Optional[str] = None, run: bool = False, wait: bool = True, timeout: float = 600,
                        poll_interval: float = 0.5) -> dict:
        """Set the State rules tab of the open browser: a rule set (dict, or a ``*.staterules.json`` path read by the
        server), the anchor mode (``"genes"`` in view, ``"picked"`` genes, ``"bed"`` sites, ``"table"`` a TSS/TES table),
        ``kinds`` (``["tss"]``, ``["tes"]`` or both), picked ``genes``, a ``bed`` / ``table`` path, and ``run`` it.

        ``run=True`` opens the tab and runs it under a request id; with ``wait`` (default) this returns only when the
        browser says the run finished (``get_state_rules()``'s ``last_run``), and raises RuntimeError with the
        browser's reason when it failed or was refused (the classic hub has no State rules tab), TimeoutError after
        ``timeout`` seconds. ``wait=False`` returns the settings reply and the ``run_request`` id at once."""
        update: Dict[str, Any] = {}
        if rules is not None:
            update["rules"] = self._state_rules_or_current(rules)
            if isinstance(rules, str):
                update["path"] = rules
        if path is not None:
            update["path"] = path
        if anchors is not None:
            if anchors not in ("genes", "picked", "bed", "table"):
                raise ValueError("anchors must be 'genes', 'picked', 'bed' or 'table'")
            update["anchorMode"] = anchors
        if kinds is not None:
            update["kinds"] = [k for k in kinds if k in ("tss", "tes")] or ["tss"]
        if genes is not None:
            update["pickedGenes"] = [str(g) for g in genes]
        if bed is not None:
            update["bedPath"] = bed
        if table is not None:
            update["tablePath"] = table
        request = None
        if run:
            import uuid
            request = f"py-{uuid.uuid4().hex[:12]}"
            update["run"] = request
        reply = self._post("/api/jupyter/settings", {"state_rules": update})
        if request is None:
            return reply
        if not wait:
            return {**(reply if isinstance(reply, dict) else {}), "run_request": request}
        return self._wait_state_run(request, timeout=timeout, poll_interval=poll_interval)

    def _wait_state_run(self, request: str, *, timeout: float, poll_interval: float) -> dict:
        """Poll the browser's State rules snapshot until the run request ``request`` finished, failed or was refused."""
        import time
        deadline = time.monotonic() + float(timeout)
        seen = False
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError(f"State rules run {request} not finished after {timeout} s (is a browser connected, "
                                   "with the hub open?)")
            snap = self.get_state_rules() or {}
            if time.monotonic() > deadline:
                raise TimeoutError(f"State rules run {request} not finished after {timeout} s (is a browser connected, "
                                   "with the hub open?)")
            req = snap.get("run_request") or {}
            outcome = next((o for o in reversed(snap.get("request_outcomes") or []) if isinstance(o, dict)
                            and o.get("id") == request), None)
            if not snap or "run_request" not in snap:
                pass   # no snapshot yet (or a failed read): nothing to judge
            elif outcome is not None:
                # The request's own recorded outcome, whoever owns the slot now (audit 63 e4: a run that failed and
                # then lost the slot to a newer request is a failure, never reported as done).
                if outcome.get("status") == "done":
                    return snap
                if outcome.get("status") == "replaced":
                    raise RuntimeError(f"State rules run {request} was replaced by another run request "
                                       f"({req.get('id')}): {outcome.get('message') or ''}".rstrip(": "))
                if outcome.get("status") == "refused":
                    raise RuntimeError(f"State rules run refused: {outcome.get('message') or 'no reason given'}")
                raise RuntimeError(f"State rules run error: {outcome.get('message') or 'no reason given'}")
            elif req.get("id") == request:
                seen = True
                if req.get("status") in ("error", "refused"):
                    raise RuntimeError(f"State rules run {req['status']}: {req.get('message') or 'no reason given'}")
                if req.get("status") == "done" and (snap.get("last_run") or {}).get("request") == request:
                    return snap
            elif request in (snap.get("replaced_requests") or []):
                # A newer request replaced this one before it finished (audit 63 o1/e3: even with its table already
                # shown, its server check had not answered).
                raise RuntimeError(f"State rules run {request} was replaced by another run request ({req.get('id')})")
            elif (snap.get("last_run") or {}).get("request") == request and "request_outcomes" not in snap:
                # An older browser without per-request outcomes: this run finished and a later request owns the slot.
                return snap
            elif seen and (snap.get("last_run") or {}).get("request") != request:
                # Another notebook's request replaced this one before it finished: never report another run as this.
                raise RuntimeError(f"State rules run {request} was replaced by another run request ({req.get('id')})")
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"State rules run {request} not finished after {timeout} s (is a browser connected, "
                                   "with the hub open?)")
            time.sleep(max(0.0, min(float(poll_interval), left)))

    STATE_RULES_FILTER_DOC = (
        "Read filters (each None: the client's read policy, else the server's defaults, as every analysis): "
        "``min_footprints`` (-1: all reads, including uncalled; 0: every called read), ``spanning`` (Spanning reads "
        "only: reads spanning ``view``, default the region or the browser's view), ``signal_filters`` (the toolbar's "
        "signal filters: ``hide_background``, ``exclude_unscored``, ``require_detectable``, ``require_structure``, "
        "as names or a dict, e.g. ``['hide_background']`` or ``{'hide_background': True}``; the browser's camelCase "
        "names are accepted; unknown names are refused), ``min_fp_quality``, ``include_duplicates``, "
        "``include_qcfail``; ``hidden_reads``: {dataset: [read ids]} left out as Hide read leaves them out "
        "(``'browser'``: the browser's, ``get_feature_selection()['hidden_reads']``); ``read_ids``: {dataset: [read "
        "ids]} the only reads of that dataset read (a panel's Keep only or focused cluster).")

    SIGNAL_FILTER_NAMES = {"hide_background": "hideBackground", "exclude_unscored": "excludeUnscored",
                           "require_detectable": "requireDetectable", "require_structure": "requireStructure"}

    @classmethod
    def _signal_filter_dict(cls, value) -> dict:
        """The toolbar's signal filters as the server reads them ({camelCase name: bool}) from names (snake_case or
        the browser's camelCase) or a dict of them; an unknown name is refused, never silently off."""
        names = cls.SIGNAL_FILTER_NAMES
        known = {**names, **{v: v for v in names.values()}}
        if isinstance(value, str):
            value = [value]
        if isinstance(value, dict):
            items = list(value.items())
        elif isinstance(value, (list, tuple, set)):
            items = [(k, True) for k in value]
        else:
            raise ValueError("signal_filters is a list of names or a dict, e.g. ['hide_background']")
        out = {v: False for v in names.values()}
        for k, on in items:
            if str(k) not in known:
                raise ValueError(f"Unknown signal filter {k!r}: use {', '.join(names)}")
            out[known[str(k)]] = bool(on)
        return out

    def _state_rules_filters(self, body: dict, *, min_footprints=None, spanning=None, view=None, signal_filters=None,
                             min_fp_quality=None, include_duplicates=None, include_qcfail=None, hidden_reads=None,
                             region: Optional[dict] = None, read_ids=None) -> dict:
        """A State rules request's read filters as the browser sends them (query params; ``view`` / ``hidden_reads``
        in the body): the params for :meth:`_hub_request` (the call's values win over the client's read policy)."""
        params: Dict[str, Any] = {}
        if min_footprints is not None:
            mf = int(min_footprints)
            if mf < -1:
                raise ValueError("min_footprints is an integer >= -1 (-1: all reads, including uncalled)")
            params["min_footprints"] = mf
            params["hide_uncalled"] = "false" if mf < 0 else "true"
        if signal_filters is not None:
            params["signal_filters"] = json.dumps(self._signal_filter_dict(signal_filters), sort_keys=True)
        if min_fp_quality is not None:
            params["min_fp_quality"] = int(min_fp_quality)
        if include_duplicates is not None:
            params["include_duplicates"] = str(bool(include_duplicates)).lower()
        if include_qcfail is not None:
            params["include_qcfail"] = str(bool(include_qcfail)).lower()
        if spanning is not None:
            params["spanning"] = str(bool(spanning)).lower()
        # Spanning reads only: the call's, else the client's read policy (set_read_policy(spanning=True), which the
        # session puts on the URL): the server applies it only over a view, so the view goes with it either way
        # (merge audit 63 Codex r1 #6).
        effective = spanning if spanning is not None else self.get_read_policy().get("spanning")
        if effective:
            if view is None:
                reg = region or self.get_region()
                view = (int(reg["start"]), int(reg["end"]))
            body["view"] = [int(view[0]), int(view[1])]
        elif view is not None:
            body["view"] = [int(view[0]), int(view[1])]
        if isinstance(hidden_reads, str):
            if hidden_reads != "browser":
                raise ValueError("hidden_reads is {dataset: [read ids]} or 'browser'")
            sel = self.get_feature_selection() or {}
            if "hidden_reads" not in sel:
                raise RuntimeError("The browser has not reported its hidden reads (open it, or pass "
                                   "hidden_reads={dataset: [read ids]})")
            hidden_reads = sel.get("hidden_reads") or {}
        if hidden_reads:
            body["hidden_reads"] = {str(k): [str(x) for x in v] for k, v in dict(hidden_reads).items()}
        if read_ids is not None:
            # The reads a panel shows when it restricts them (Keep only, a focused cluster), as the browser's tab
            # sends them (3.1.4 merge Codex #7); a dataset not named keeps every read.
            if not isinstance(read_ids, dict):
                raise ValueError("read_ids is {dataset: [read ids]}")
            body["read_ids"] = {str(k): [str(x) for x in v] for k, v in read_ids.items()}
        return params

    def label_states(self, rules=None, anchors="tss", *, datasets: Union[str, Sequence[str], None] = None,
                     region: Optional[dict] = None, layers: bool = True, joint: Optional[Sequence[str]] = None,
                     max_reads: int = 20000, out_tsv: Optional[str] = None, min_footprints: Optional[int] = None,
                     spanning: Optional[bool] = None, view: Optional[Sequence[int]] = None,
                     signal_filters: Optional[dict] = None, min_fp_quality: Optional[int] = None,
                     include_duplicates: Optional[bool] = None, include_qcfail: Optional[bool] = None,
                     hidden_reads=None, read_ids=None) -> dict:
        """Label reads at anchors with a rule set, with the Python twin of the browser's State rules engine
        (``browser/services/state_rules.py``, pinned to it by a shared golden).

        Args:
            rules: A rule set (dict, schema ``fiberbrowser.state_rules.v1``), a ``*.staterules.json`` path, or None for
                the browser's current one (else the built-in illustrative example, which is not tuned to any data).
            anchors: Anchor dicts, ``"tss"`` / ``"tes"`` / ``"tss+tes"`` (genes in ``region`` or the view), gene names,
                or a BED / TSS-TES table path.
            datasets: Dataset ids (default: all). region: ``{chrom, start, end}`` for gene anchors (default: the view).
            layers: Put the states on the reads as layers ``st_<state id>`` (colours, metaprofiles, filters, Plots,
                Quantify and figures read them). A BAM that already carries the states (``@CO MA-TYPES``) is read
                directly (``mode == "precomputed"``) and gets no new layers.
            joint: Two anchor ids: also the joint states of reads evaluated at both.
            out_tsv: Also write the table as TSV.
            min_footprints, spanning, view, signal_filters, min_fp_quality, include_duplicates, include_qcfail,
                hidden_reads, read_ids: the read filters (see ``STATE_RULES_FILTER_DOC``). Anchors on several chromosomes are
                refused: label one chromosome per call.

        Every call is read whole (its reference span, unclipped by the region). ``clipped`` counts per dataset the
        reads whose source keeps no whole span for a call the region cut: they are evaluated on the clipped call, never
        left out.

        Returns ``{rules, table: [{anchor, state, dataset, k, n, share, lo, hi}], tsv, mode, precomputed, datasets,
        anchors, region, layers, truncated, clipped, joint?}``.
        """
        rs = self._state_rules_or_current(rules)
        body = {"rules": rs, "anchors": self._state_anchors(anchors, region=region), "layers": bool(layers),
                "max_reads": int(max_reads)}
        if datasets is not None:
            body["dataset_ids"] = self._hub_datasets(datasets)
        if joint:
            body["joint"] = list(joint)[:2]
        params = self._state_rules_filters(body, min_footprints=min_footprints, spanning=spanning, view=view,
                                           signal_filters=signal_filters, min_fp_quality=min_fp_quality,
                                           include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                                           hidden_reads=hidden_reads, region=region, read_ids=read_ids)
        out = self._hub_request("post", "/api/state_rules/label", body, params=params or None, timeout=1800)
        if out_tsv:
            with open(out_tsv, "w", encoding="utf-8") as fh:
                fh.write(out.get("tsv") or "")
        return out

    def get_read_states(self, rules=None, anchors="tss", *, datasets: Union[str, Sequence[str], None] = None,
                        region: Optional[dict] = None, max_reads: int = 20000, **read_filters) -> List[dict]:
        """Per read x anchor states: ``[{dataset, read, anchor, states: {state: '1'|'0'|'.'}, calls: {state: [[s, e]]}}]``
        ('.' = not evaluable: the read does not cover what the state reads). No layers are attached. ``read_filters``:
        as :meth:`label_states` (min_footprints, spanning, view, signal_filters, ..., hidden_reads)."""
        rs = self._state_rules_or_current(rules)
        body = {"rules": rs, "anchors": self._state_anchors(anchors, region=region), "layers": False, "rows": True,
                "max_reads": int(max_reads)}
        if datasets is not None:
            body["dataset_ids"] = self._hub_datasets(datasets)
        params = self._state_rules_filters(body, region=region, **read_filters)
        return self._hub_request("post", "/api/state_rules/label", body, params=params or None, timeout=1800).get("rows") or []

    def quantify_states(self, rules=None, anchors="tss", *, datasets: Union[str, Sequence[str], None] = None,
                        region: Optional[dict] = None, joint: Optional[Sequence[str]] = None,
                        out_tsv: Optional[str] = None, **read_filters) -> dict:
        """The State rules table without attaching layers: share of reads in each state per anchor and dataset, with
        Wilson 95% intervals (and the joint states at two anchors with ``joint``). Same return as :meth:`label_states`;
        ``read_filters`` as there."""
        return self.label_states(rules, anchors, datasets=datasets, region=region, layers=False, joint=joint,
                                 out_tsv=out_tsv, **read_filters)

    def write_state_bam(self, output: str, rules=None, anchors="tss", *, dataset: Optional[str] = None,
                        region: Optional[dict] = None, **read_filters) -> dict:
        """Write a BAM dataset's records over the anchors' windows with the state layers in their MA tags
        (``st_<id>.:start-len``, molecular coordinates), ``XS:Z`` and ``@CO MA-TYPES``; FiberBrowser reads it back as
        precomputed states. Only the reads the read track shows are written (the read filters; the client's read policy
        rides on the request); with Min footprint quality set it is refused. Whole BAMs: the FiberHMM command
        ``fiberhmm-label-states``. ``read_filters``: as :meth:`label_states` (min_footprints, spanning, view,
        signal_filters, ..., hidden_reads)."""
        rs = self._state_rules_or_current(rules)
        body = {"output": output, "rules": rs, "anchors": self._state_anchors(anchors, region=region)}
        if dataset is not None:
            body["dataset_id"] = self.resolve_dataset_id(dataset)
        params = self._state_rules_filters(body, region=region, **read_filters)
        return self._hub_request("post", "/api/state_rules/write_bam", body, params=params or None, timeout=1800)

    def figure_states(self, rules=None, anchors="tss", *, states: Optional[Sequence[str]] = None,
                      datasets: Union[str, Sequence[str], None] = None, label_region: Optional[dict] = None,
                      **figure_kwargs):
        """A figure with the state layers drawn on the reads: :meth:`label_states` (layers on), the ``st_<id>`` layers
        switched on in the browser's layer toggles (``states``: only these ids), then :meth:`figure` with
        ``figure_kwargs`` (region, format, engine ...). The table is drawn by the browser's tab, not by figures
        (``figure(tracks=['hub'])`` is refused); its numbers are :meth:`quantify_states`."""
        out = self.label_states(rules, anchors, datasets=datasets, region=label_region, layers=True)
        wanted = None if states is None else {str(s) for s in states}
        names = sorted({n for ids in (out.get("layers") or {}).values() for n in ids
                        if wanted is None or n[len("st_"):] in wanted})
        if out.get("mode") == "precomputed":
            names = sorted({n for m in (out.get("precomputed") or {}).values() for sid, n in m.items() if wanted is None or sid in wanted})
        if names:
            self.set_display_settings(enabled_mod_types={n: True for n in names})
        return self.figure(**figure_kwargs)

    def clear_state_layers(self) -> dict:
        """Remove the ``st_<id>`` state layers from every dataset."""
        return self._hub_request("post", "/api/state_rules/clear_layers", {})

    # ---------- end of the feature hub (3.2) section ----------

    # ---------- Variants (3.2.1) ----------
    # The Variants panel's analyses from Python, over the endpoints the browser calls (part 1: methods over existing
    # endpoints). Each public method here has a row in tests/test_variants_parity.py VARIANTS_PARITY and in
    # docs/jupyter-api.md ("Variants (3.2.1)").

    # The SNP tab's scan defaults (features/variants/api.ts DEFAULT_SNP_PARAMS; services/variants_endpoint.py
    # scan_params), the lens's defaults (features/insertion/insertionLensModel.ts targetForCluster) and its anchors.
    VARIANT_SNP_DEFAULTS = {"min_maf": 0.1, "min_depth": 20, "both_strands": True, "min_bq": 20, "min_mapq": 0, "mode": "auto"}
    # The insertion options (server defaults when absent): Find, its scans and the panel's filters take them too (G5 #21).
    VARIANT_SNP_OPTIONAL = ("inserted_min_fraction", "unknown_read_bases")
    VARIANT_SNP_COLUMNS = ("id", "pos", "kind", "ref", "alleles", "alt", "length", "depth", "counts", "minor", "maf",
                           "strands", "strand_balance", "both_strands", "daf_safe", "daf_reason", "low_depth", "passes",
                           "dataset_id", "chrom", "scan_key")
    VARIANT_REF_KINDS = ("sv", "var-snp", "var-diff", "graph-bubble")
    LENS_ANCHORS = ("left", "right", "stretch", "consensus")
    LENS_DEFAULT_FLANK = 1000          # native lens (the lens's 1 kb button)
    LENS_LIFTED_FLANK = 0              # a lifted difference's detailed workspace opens with no flank, anchored left
    LENS_DEFAULT_TOLERANCE = 50
    LENS_DEFAULT_MIN_LEN = 50
    LINKAGE_WINDOW = 10_000            # variant_linkage without a region (and no browser view on the SV): SV ± this
    DFAM_MESSAGE = ("Searching Dfam online sends the insertion's sequence to dfam.org. Pass confirm=True to send it "
                    "(the panel asks the same in its 'Search Dfam online…' step); the local search (dfam=False) sends "
                    "nothing.")
    ALT_ALLELE_PREVIEW_MESSAGE = (
        "Alt-allele panels (an insertion's carriers on its alternate allele) are a Preview feature and Preview "
        "features are off on this computer. Turn on Settings → Show preview features in the browser, or pass "
        "enable_preview=True (which turns them on, as Settings does).")
    LENS_FIGURE_MESSAGE = (
        "The insertion lens picture is drawn by the browser, not by figure engines: export it from the open browser "
        "with the lens's 'Save PNG' (its raster export, under Variants › Inspect › Reads). Its numbers are in "
        "Python: insertion_lens() (carriers and reference reads in insertion-local coordinates, the consensus and "
        "the summary counts) and identify_insertion().")

    def _variants_get(self, path: str, params: dict) -> dict:
        """GET with the server's own message on an error (``_get`` hides it)."""
        r = self._http_session().get(f"{self.url}{path}", params=params, timeout=1800)
        try:
            reply = r.json()
        except Exception:
            reply = {}
        if r.status_code != 200:
            raise RuntimeError(reply.get('error') or reply.get('detail') or r.text[:300] or f"{path} failed ({r.status_code})")
        return reply

    def _variants_put(self, path: str, body: dict) -> dict:
        r = self._http_session().put(f"{self.url}{path}", json=body, timeout=30)
        r.raise_for_status()
        return r.json()

    @staticmethod
    def _variants_ok(reply: dict, what: str) -> dict:
        """The lens, alt-allele and Identify routes answer 200 with ``success: false``: raise with their message."""
        if isinstance(reply, dict) and reply.get("success") is False:
            raise RuntimeError(reply.get("error") or reply.get("reason") or f"{what} failed")
        return reply

    @staticmethod
    def _genome_query(path: str, genome: Optional[str]) -> str:
        from urllib.parse import quote
        return f"{path}?panel_genome={quote(str(genome))}" if genome else path

    # The read filters a Variants request carries (the browser's signalFilterUrl query keys).
    VARIANT_READ_FILTER_KEYS = ("min_footprints", "min_fp_quality", "include_duplicates", "include_qcfail",
                                "hide_uncalled", "spanning", "signal_filters", "max_terminal_gap")

    # Signal filters by the server's names (services/signal_evidence.py FILTER_KEYS), and their snake_case spellings.
    SIGNAL_FILTER_KEYS = {"hideBackground": "hideBackground", "excludeUnscored": "excludeUnscored",
                          "requireDetectable": "requireDetectable", "requireStructure": "requireStructure",
                          "hide_background": "hideBackground", "exclude_unscored": "excludeUnscored",
                          "require_detectable": "requireDetectable", "require_structure": "requireStructure"}

    @staticmethod
    def _flag_value(key: str, value) -> bool:
        """A read-filter toggle: a bool, 0 / 1, or "true" / "false" (any case); anything else is refused (Codex m2 #9:
        the string "false" is not true)."""
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0"):
            return value.strip().lower() in ("true", "1")
        raise ValueError(f"{key} must be True or False, not {value!r}")

    def _browser_quality_filters_can_drop(self) -> bool:
        """Whether the workspace's active quality filters can drop reads (matching read_quality_filters.py)."""
        settings = self._settings_snapshot()
        filters = settings.get("quality_filters")
        if filters is None and (
            getattr(self, "_session", None) is not None
            or "_get" in getattr(self, "__dict__", {})
            or type(self).get_quality_filters is not BrowserClient.get_quality_filters
        ):
            try:
                filters = self.get_quality_filters()
            except Exception:  # noqa: BLE001 - offline / stub client
                filters = []
        if not isinstance(filters, (list, tuple)):
            return False
        for f in filters:
            if not isinstance(f, dict) or f.get("enabled") is False:
                continue
            layer = str(f.get("layer") or "").strip().lower()
            qname = str(f.get("quality_name") or f.get("qualityName") or "").strip().lower()
            if layer in ("*", "nuc", "nucleosome") or qname == "nq":
                return True
        return False

    def _variants_reads(self, read_filters: Optional[dict] = None, policy: Optional[dict] = None, **given) -> dict:
        """One effective read-filter snapshot for every request of a Variants call (audit 63 D-8): the open browser's
        read query (the one its Variants requests carry: variants_state.read_query, else its synced read filters),
        under this client's read policy (set_read_policy), under an evidence ``policy`` naming duplicates or QC-fail
        reads (includeDuplicates / includeQcFail), under the call's own values (``read_filters`` and the keyword
        arguments). None anywhere: not given (the layer below stands).

        Min footprints and uncalled reads are one setting (Codex m2 #1): -1 is "All reads, including uncalled"
        (``hide_uncalled`` false); a layer's ``min_footprints`` wins over its ``hide_uncalled``; ``hide_uncalled``
        false is -1, true brings -1 back to the default threshold and leaves any other threshold.

        Returns ``{"query": {param: str}, "include_duplicates", "include_qcfail", "hide_uncalled", "min_footprints",
        "min_fp_quality", "spanning", "signal_filters"}``: ``query`` goes on the request URL (the server's
        SignalFilterMiddleware and scan identity read it there), the rest fills the body fields of endpoints that take
        them."""
        rf = {k: v for k, v in dict(read_filters or {}).items()}
        unknown = sorted(set(rf) - set(self.VARIANT_READ_FILTER_KEYS))
        if unknown:
            raise ValueError("Unknown read filter(s): " + ", ".join(unknown) + " (read filters: "
                             + ", ".join(self.VARIANT_READ_FILTER_KEYS) + ")")
        rf = {k: v for k, v in rf.items() if v is not None}
        rf.update({k: v for k, v in given.items() if v is not None})
        settings = self._settings_snapshot()
        vstate = settings.get("variants_state") if isinstance(settings.get("variants_state"), dict) else {}
        q: Dict[str, str] = {}
        if isinstance(vstate.get("read_query"), dict):
            q = {str(k): str(v) for k, v in vstate["read_query"].items() if k in self.VARIANT_READ_FILTER_KEYS}
        elif settings:
            mf = settings.get("min_footprints")
            if mf is not None and int(mf) != DEFAULT_MIN_FOOTPRINTS:
                q["min_footprints"] = str(int(mf))
            if mf is not None and int(mf) < 0:
                q["hide_uncalled"] = "false"
            if settings.get("min_fp_quality"):
                q["min_fp_quality"] = str(int(settings["min_fp_quality"]))
            if settings.get("show_duplicate_reads"):
                q["include_duplicates"] = "true"
            if settings.get("show_qc_fail_reads"):
                q["include_qcfail"] = "true"
            if settings.get("spanning_only"):
                q["spanning"] = "true"
        # The browser's own: Min footprints (-1 when it shows uncalled reads), the toggles, quality and signal filters.
        mf = (int(q["min_footprints"]) if "min_footprints" in q else
              -1 if q.get("hide_uncalled") == "false" else DEFAULT_MIN_FOOTPRINTS)
        flags = {k: q.get(k) == "true" for k in ("include_duplicates", "include_qcfail", "spanning")}
        quality = int(q.get("min_fp_quality") or 0)
        # Hide terminal gaps / Max gap (bp; 0: off): the browser's read query carries it off its default (merge audit 63).
        gap = int(q["max_terminal_gap"]) if str(q.get("max_terminal_gap", "")).strip().isdigit() else DEFAULT_MAX_TERMINAL_GAP
        signals = None
        raw_signals = q.get("signal_filters")     # the browser's own string, sent as it is unless a layer sets them
        if q.get("signal_filters"):
            try:
                signals = {str(k): bool(v) for k, v in json.loads(q["signal_filters"]).items()}
            except (ValueError, AttributeError):
                signals = None
        pol = {}
        for k, v in dict(policy or {}).items():
            key = {"includeDuplicates": "include_duplicates", "includeQcFail": "include_qcfail"}.get(k, k)
            if key in ("include_duplicates", "include_qcfail") and v is not None:
                pol[key] = v
        client = {k: v for k, v in self.get_read_policy().items() if v is not None}
        if client.get("hide_uncalled") is False:
            # The client's call rule as _call_rule reads it: uncalled reads shown is All reads, whatever threshold
            # an earlier set_read_policy stored (Codex 321 r2 #9).
            client["min_footprints"] = -1
        for layer in (client, pol, rf):
            for key in ("include_duplicates", "include_qcfail", "spanning"):
                if key in layer:
                    flags[key] = self._flag_value(key, layer[key])
            if "min_fp_quality" in layer:
                try:
                    v = int(layer["min_fp_quality"])
                except (TypeError, ValueError):
                    raise ValueError(f"min_fp_quality must be an integer 0-255, not {layer['min_fp_quality']!r}") from None
                if not 0 <= v <= 255:
                    raise ValueError("min_fp_quality must be 0-255")
                quality = v
            if "max_terminal_gap" in layer:
                try:
                    v = int(layer["max_terminal_gap"])
                except (TypeError, ValueError):
                    raise ValueError(f"max_terminal_gap must be an integer, not {layer['max_terminal_gap']!r}") from None
                if v < 0 or isinstance(layer["max_terminal_gap"], bool):
                    raise ValueError("max_terminal_gap must be 0 (off) or more")
                gap = v
            if "min_footprints" in layer:
                if isinstance(layer["min_footprints"], bool):
                    raise ValueError("min_footprints must be an integer, -1 (all reads, including uncalled) or more")
                try:
                    v = int(layer["min_footprints"])
                except (TypeError, ValueError):
                    raise ValueError(f"min_footprints must be an integer, not {layer['min_footprints']!r}") from None
                if v < -1:
                    raise ValueError("min_footprints must be -1 (all reads, including uncalled) or more")
                mf = v
            elif "hide_uncalled" in layer:
                if not self._flag_value("hide_uncalled", layer["hide_uncalled"]):
                    mf = -1
                elif mf < 0:
                    mf = DEFAULT_MIN_FOOTPRINTS      # uncalled hidden again: back to the default threshold
            if "signal_filters" in layer:
                sf = layer["signal_filters"]
                if isinstance(sf, str):
                    sf = json.loads(sf)
                if not isinstance(sf, dict):
                    raise ValueError("signal_filters must be a dict of filter name -> True/False")
                out = {}
                for k, v in sf.items():
                    name = self.SIGNAL_FILTER_KEYS.get(str(k))
                    if name is None:
                        raise ValueError(f"Unknown signal filter {k!r} (signal filters: hideBackground, excludeUnscored, "
                                         "requireDetectable, requireStructure)")
                    out[name] = self._flag_value(f"signal_filters.{k}", v)
                # every filter, in the server's order (the browser sends JSON.stringify of all four)
                signals = {name: out.get(name, False) for name in dict.fromkeys(self.SIGNAL_FILTER_KEYS.values())}
                raw_signals = None
        # The browser's encoding (signalFilterParams): only what differs from the server's defaults.
        q = {}
        if mf != DEFAULT_MIN_FOOTPRINTS:
            q["min_footprints"] = str(mf)
        if mf < 0:
            q["hide_uncalled"] = "false"
        if quality > 0:
            q["min_fp_quality"] = str(quality)
        for key, on in flags.items():
            if on:
                q[key] = "true"
        if signals and any(signals.values()):
            q["signal_filters"] = raw_signals or json.dumps(signals, separators=(",", ":"))
        if gap != DEFAULT_MAX_TERMINAL_GAP:
            q["max_terminal_gap"] = str(gap)
        explicit_min = "min_footprints" in q
        # The snapshot is final: a key it leaves at the server's default that the client's read policy would fill on
        # the URL (_with_read_policy) goes explicit, so an explicit default in the call is never replaced by the policy
        # (merge audit 63 Codex 321 r1 #5). Without a client policy the URL is as the browser sends it.
        explicit = {"min_footprints": str(mf), "hide_uncalled": "false" if mf < 0 else "true",
                    "min_fp_quality": str(quality), "max_terminal_gap": str(gap),
                    "signal_filters": json.dumps({k: bool((signals or {}).get(k)) for k in
                                                  dict.fromkeys(self.SIGNAL_FILTER_KEYS.values())}, separators=(",", ":")),
                    **{k: "true" if on else "false" for k, on in flags.items()}}
        pol_keys = set(self.get_read_policy())
        for key in self._policy_query():
            # (Min footprints / the uncalled rule: only when the policy sets them; else the URL's default stands)
            set_by_policy = (key in pol_keys or key == "hide_uncalled" and "min_footprints" in pol_keys
                             or key == "min_footprints" and "hide_uncalled" in pol_keys)
            if key == "hide_uncalled" and "min_footprints" in q:
                continue          # the URL's threshold decides the uncalled rule (_with_read_policy adds none then)
            if key not in q and key in explicit and set_by_policy:
                q[key] = explicit[key]
        return {"query": q, "include_duplicates": flags["include_duplicates"], "include_qcfail": flags["include_qcfail"],
                "hide_uncalled": mf >= 0, "min_footprints": mf if explicit_min else None,
                "min_fp_quality": quality, "spanning": flags["spanning"],
                "signal_filters": dict(signals) if signals and any(signals.values()) else None,
                "max_terminal_gap": gap}

    @staticmethod
    def _variants_url(path: str, reads: dict, genome: Optional[str] = None) -> str:
        """``path`` with a Variants read snapshot's query (and the panel genome)."""
        from urllib.parse import urlencode
        params = dict(reads.get("query") or {})
        if genome:
            params["panel_genome"] = str(genome)
        return f"{path}?{urlencode(params)}" if params else path

    @staticmethod
    def _uncalled_query(path: str, policy: dict) -> str:
        """``path`` with the read policy's uncalled-read rule in its query, as the browser's signalFilterUrl sends it
        on every request (the server reads it there, SignalFilterMiddleware); unchanged when the rule is not set."""
        if "hide_uncalled" not in policy:
            return path
        return f"{path}{'&' if '?' in path else '?'}hide_uncalled={str(bool(policy['hide_uncalled'])).lower()}"

    def _variants_region(self, region) -> tuple:
        """(chrom, start, end) from ``"chr3:1,000-2,000"``, ``(chrom, start, end)``, a dict, or None (the view)."""
        if region is None:
            region = self.get_region()
        if isinstance(region, str):
            return self._parse_region_string(region)
        if isinstance(region, dict):
            return str(region["chrom"]), int(region["start"]), int(region["end"])
        chrom, start, end = region
        return str(chrom), int(start), int(end)

    def _variant_ref(self, ref, dataset: Optional[str] = None) -> dict:
        """One variant ref as ``{kind, dataset, chrom, t, ref, len, pos, id, target, row}``.

        Accepted: a FeatureRef dict (``kind`` sv / var-snp / var-diff / graph-bubble, ``source``, ``id``, ``dataset_id``,
        ``chrom``, ``start``, ``end``; an ``sv`` id is ``"<I|D>:<ref>:<len>"``), a hub hit (``set_id`` + ``hit_id``, or a
        query_hits() row), a scan_snps() row, or a simple dict: ``{"chrom", "pos" (or "ref" / "start"), "len" (or
        "length"), "t" ("I" / "D"), "dataset"}``; a lifted difference as ``{"dataset", "chrom", "ref_start",
        "ref_end", "alt_bp", "id"}`` or with its frozen ``target``."""
        if hasattr(ref, "to_dict") and not isinstance(ref, dict):
            ref = ref.to_dict()
        if not isinstance(ref, dict):
            raise ValueError("A variant ref is a dict: a FeatureRef (kind, source, id), a hub hit (set_id, hit_id), a "
                             "scan_snps() row, or {'chrom', 'pos', 'len', 'dataset'}")
        r = dict(ref)
        if isinstance(r.get("hit"), dict) and (r.get("set_id") or r.get("setId")):
            r = {**dict(r["hit"]), "set_id": r.get("set_id") or r.get("setId")}
        for camel, snake in (("datasetId", "dataset_id"), ("setId", "set_id"), ("hitId", "hit_id"), ("hubHit", "hub_hit")):
            if camel in r and snake not in r:
                r[snake] = r.pop(camel)
        out: Dict[str, Any] = {"kind": None, "dataset": r.get("dataset") or r.get("dataset_id") or dataset,
                               "chrom": r.get("chrom"), "t": None, "ref": None, "len": None, "pos": None,
                               "id": r.get("id"), "target": None, "row": r}
        set_id, hit_id = str(r.get("set_id") or ""), str(r.get("hit_id") or "")
        kind = r.get("kind")
        if "scan_key" in r and kind in ("snv", "ins", "del"):
            kind = "var-snp"                                         # a scan_snps() row (its 'kind' is the SNP's)
        if not kind and set_id:
            kind = ("sv" if set_id == "browser:sv" else "var-diff" if set_id.startswith("browser:diff:")
                    else "var-snp" if set_id.startswith("browser:snp:") else "graph-bubble"
                    if set_id.startswith("browser:graph:") else None)
            if kind is None:
                raise ValueError(f"Not a variant hub hit: set {set_id!r}")
        if kind and kind not in self.VARIANT_REF_KINDS:
            raise ValueError(f"Not a variant ref (kind {kind!r}): variants are " + ", ".join(self.VARIANT_REF_KINDS))
        if kind == "sv" and hit_id.startswith("sv:") and not r.get("id"):
            chrom, t, p, n = hit_id[3:].rsplit(":", 3)            # the hub's 'sv:<chrom>:<t>:<ref>:<len>'
            out["chrom"] = out["chrom"] or chrom
            r["id"] = f"{t}:{p}:{n}"
            legacy = [x for x in r.get("legacyRefs") or [] if isinstance(x, dict)]
            if not out["dataset"] and legacy:
                out["dataset"] = legacy[0].get("datasetId") or legacy[0].get("dataset_id")
        if kind == "sv":
            parts = str(r.get("id") or "").split(":")
            if len(parts) != 3 or parts[0] not in ("I", "D"):
                raise ValueError(f"An sv ref's id is '<I|D>:<ref>:<len>' (got {r.get('id')!r})")
            out.update(kind="sv", t=parts[0], ref=int(parts[1]), len=int(parts[2]), pos=int(parts[1]))
            out["dataset"] = out["dataset"] or r.get("source")
            return out
        if kind == "var-diff" or (kind is None and (isinstance(r.get("target"), dict) or "alt_bp" in r)):
            out["kind"] = "var-diff"
            if set_id.startswith("browser:diff:"):
                out["dataset"] = out["dataset"] or set_id[len("browser:diff:"):]
                out["id"] = out["id"] or hit_id
            src = str(r.get("source") or "")
            if src.startswith("browser:diff:"):
                out["dataset"] = out["dataset"] or src[len("browser:diff:"):]
            target = r.get("target") if isinstance(r.get("target"), dict) else None
            if target is None:
                # A Find row's difference: its target in its hub hit's spec, or in its dataset's (stateSpec.byDataset,
                # Codex audit 63 G3 #7)
                hub = r.get("hub_hit") if isinstance(r.get("hub_hit"), dict) else {}
                spec = hub.get("stateSpec") if isinstance(hub.get("stateSpec"), dict) else {}
                by = spec.get("byDataset") if isinstance(spec.get("byDataset"), dict) else {}
                subs = [by.get(out["dataset"])] if out["dataset"] else list(by.values())
                own = [x for x in subs if isinstance(x, dict) and x.get("kind") == "difference" and isinstance(x.get("target"), dict)]
                target = spec.get("target") if isinstance(spec.get("target"), dict) else (own[0]["target"] if len(own) == 1 else None)
                if target is not None and len(own) == 1 and own[0].get("item_id") and not out["id"]:
                    out["id"] = own[0]["item_id"]
            detail = r.get("detail") if isinstance(r.get("detail"), dict) else {}
            if target is None:
                start = r.get("ref_start", r.get("t_start", r.get("start")))
                end = r.get("ref_end", r.get("t_end", r.get("end")))
                alt_bp = r.get("alt_bp", detail.get("alt_bp"))
                if start is None or end is None or alt_bp is None or not out["chrom"]:
                    raise ValueError("A lifted difference needs chrom, ref_start, ref_end and alt_bp (or its frozen "
                                     "'target'), plus its dataset")
                target = {"target_id": str(out["id"] or f"{out['chrom']}:{int(start)}-{int(end)}:{int(alt_bp)}"),
                          "revision": 1, "target_type": "geometry", "chrom": out["chrom"],
                          "ref_start": int(start), "ref_end": int(end), "alt_bp": int(alt_bp)}
            out["target"] = target
            out["chrom"] = out["chrom"] or target.get("chrom")
            out.update(t="I" if int(target.get("alt_bp") or 0) > 0 else "D", ref=int(target["ref_start"]),
                       len=int(target.get("alt_bp") or 0) or (int(target["ref_end"]) - int(target["ref_start"])),
                       pos=int(target["ref_start"]))
            return out
        if kind == "var-snp":
            out["kind"] = "var-snp"
            out["pos"] = int(r["pos"]) if r.get("pos") is not None else (int(r["start"]) if r.get("start") is not None else None)
            # The dataset and chromosome its id ('snp:<dataset>:<chrom>:<id>'), set or hub hit name, when the ref does
            # not say; two that disagree are refused (Codex audit 63 D-17 / G3 #16: never another chromosome's call).
            rid = str(r.get("hit_id") or r.get("id") or "")
            parts = rid.split(":", 3) if rid.startswith("snp:") and rid.count(":") >= 3 else None
            hub = r.get("hub_hit") if isinstance(r.get("hub_hit"), dict) else {}
            chroms = {str(c) for c in (out["chrom"], parts[2] if parts else None, hub.get("chrom")) if c}
            if len({self._canonical_chrom(c) for c in chroms}) > 1:
                raise ValueError(f"This SNP ref names two chromosomes ({', '.join(sorted(chroms))})")
            out["chrom"] = out["chrom"] or (parts[2] if parts else None) or hub.get("chrom")
            from_set = set_id[len("browser:snp:"):].split(":", 1)[0] if set_id.startswith("browser:snp:") else None
            out["dataset"] = out["dataset"] or (parts[1] if parts and parts[1] else None) or from_set or (
                (hub.get("datasets") or [None])[0])
            return out
        # A graph bubble (its target coordinates) or a simple dict: chrom + position (+ length, type).
        out["kind"] = kind or "sv"
        p = next((r[k] for k in ("pos", "ref", "position", "start") if r.get(k) is not None), None)
        if p is None or not out["chrom"]:
            raise ValueError("A variant ref needs chrom and pos (or a FeatureRef id): {'chrom': 'chr3', 'pos': ..., "
                             "'len': ..., 'dataset': ...}")
        n = r.get("len", r.get("length", r.get("bp")))
        t = r.get("t") or r.get("type")
        t = {"insertion": "I", "ins": "I", "deletion": "D", "del": "D"}.get(str(t).lower(), t) if t else None
        if t is not None and t not in ("I", "D"):
            raise ValueError(f"t is 'I' (insertion) or 'D' (deletion), got {t!r}")
        out.update(t=t, pos=int(p), ref=int(p) if n is not None else None, len=int(n) if n is not None else None)
        return out

    def _insertion_only(self, v: dict, what: str) -> None:
        if v["kind"] == "var-snp":
            raise ValueError(f"{what} is for insertions; a SNP's reads by allele: genotype the SNP in the browser's "
                             "Variants panel (Genotype), or get its allele counts from scan_snps()")
        if v["t"] == "D":
            raise ValueError(f"{what} is for insertions; this ref is a deletion (its carriers: variant_linkage(), or "
                             "the SV row's Group / Split in the browser)")

    def scan_snps(self, dataset: Optional[str] = None, region=None, *, min_maf: float = 0.1, min_depth: int = 20,
                  both_strands: bool = True, min_bq: int = 20, min_mapq: int = 0, mode: str = "auto",
                  passing_only: bool = True, kind: str = "all", read_ids: Optional[Sequence[str]] = None,
                  include_duplicates: Optional[bool] = None, include_qcfail: Optional[bool] = None,
                  genome: Optional[str] = None, as_dataframe: bool = True, read_filters: Optional[dict] = None,
                  inserted_min_fraction: Optional[float] = None, unknown_read_bases: Optional[str] = None,
                  hidden_read_ids: Optional[Sequence[str]] = None, strand: Optional[str] = None,
                  _reads: Optional[dict] = None, _pooled: bool = False):
        """SNPs and small indels in a region, as the Variants panel's SNP scan finds them (``/api/variants/snps``,
        the same request the browser sends, so the counts are the same).

        Args:
            dataset: Dataset id (a BAM; a lifted dataset is refused by the server, as in the browser). None: the
                first loaded dataset.
            region: ``"chr3:1,000-2,000"``, ``(chrom, start, end)``, or None for the browser's view (at most 300 kb).
            min_maf / min_depth / both_strands / min_bq / min_mapq / mode: the SNP tab's filters (defaults 0.1, 20,
                True, 20, 0, "auto"; ``mode``: "auto", "basecall" or "daf" for the DAF-safe rule).
            passing_only: Only calls passing every filter (the tab's default; False = "Show calls failing a filter").
            kind: "all", "snv" (SNPs) or "indel" (the tab's Show).
            read_ids: Scan only these reads (a split panel's scan). Default: the dataset's selected panel's reads in the
                open browser when that panel shows a subset on this chromosome (Keep only, a split panel; as the
                panel's own scan), else every read. Pass ``[]`` for an explicitly empty subset.
            hidden_read_ids: Never scan these reads. Default: the reads hidden with Hide read in the open browser's
                panels of this dataset.
            strand: A DAF dataset's strand, "CT" or "GA": only that strand's reads, as a strand panel's read track
                shows them. Default: the open browser's selected panel's strand for this dataset, else both.
            include_duplicates / include_qcfail: Default: the client's read policy (set_read_policy), else the
                open browser's toggles, else hidden.
            genome: The dataset's own reference (a panel genome), when it has one.
            inserted_min_fraction: The share of an insertion's reads that must agree on its bases for them to be
                named (server default 0.6). ``unknown_read_bases``: how a read whose inserted bases are unknown is
                read, "length" (by its length, the default) or "other" (another allele).
            read_filters: The read filters (``min_footprints`` with -1 for all reads, ``min_fp_quality``,
                ``include_duplicates``, ``include_qcfail``, ``hide_uncalled``, ``spanning``, ``signal_filters``).
                Default: the open browser's, under set_read_policy: the reads the read track shows, as the
                browser's scan reads them (the scan is cached under them; find_variants() uses the same).

        Returns a DataFrame, one row per call (columns ``VARIANT_SNP_COLUMNS``: id, pos (0-based), kind, alleles,
        counts, depth, maf, strands, strand_balance, daf_safe, passes, ..., with dataset_id, chrom and scan_key so a
        row can go to select_variants()); ``df.attrs["scan"]`` holds the scan's summary (n_reads, median_depth, mode,
        chemistry, directions, hp, params, elapsed_ms, cached). ``as_dataframe=False`` returns the server's dict with
        ``snps`` filtered the same way. Plot it with pandas (``df.plot.scatter("pos", "maf")``); the SNP channel
        track itself is drawn by the browser.
        """
        if kind not in ("all", "snv", "indel"):
            raise ValueError("kind is 'all', 'snv' or 'indel'")
        if mode not in ("auto", "daf", "basecall"):
            raise ValueError("mode is 'auto', 'daf' or 'basecall'")
        chrom, start, end = self._variants_region(region)
        reads = _reads if _reads is not None else self._variants_reads(
            read_filters, include_duplicates=include_duplicates, include_qcfail=include_qcfail)
        if not dataset:
            # (the first loaded dataset, as the server resolves it, named before its displayed and hidden reads are
            # looked up: the documented default scans its displayed reads too; Codex audit 63 G9 #8)
            try:
                loaded = [d.get("id") for d in self.get_datasets() if isinstance(d, dict) and d.get("id")]
            except Exception:  # noqa: BLE001 - no dataset list: the server resolves it
                loaded = []
            dataset = loaded[0] if loaded else dataset
        body: Dict[str, Any] = {"dataset_id": dataset, "chrom": chrom, "start": int(math.floor(start)),
                                "end": int(math.ceil(end))}
        if read_ids is None and not _pooled:
            read_ids = self._browser_read_scope(dataset, chrom)
        if read_ids is not None:
            body["read_ids"] = [str(x) for x in read_ids]
        # The reads hidden with Hide read (default: the open browser's in this dataset's panels, as the browser's
        # requests send them; Codex audit 63 G5 #1): never scanned.
        if hidden_read_ids is None and not _pooled:
            hidden_read_ids = self._browser_hidden_reads([dataset]).get(dataset)
        if hidden_read_ids:
            body["hidden_read_ids"] = sorted(str(x) for x in hidden_read_ids)
        # A strand panel's strand (the open browser's, as its SNP scan sends it; 3.1.4 merge Codex #5).
        if strand is None and not _pooled:
            strand = self._browser_strands([dataset]).get(dataset)
        if strand:
            body["strand"] = str(strand).upper()
        # The read filters ride on the URL only (as the browser's signalFilterUrl sends them), the duplicate / QC-fail
        # options in the body too, from the same snapshot: Find then peeks exactly this scan.
        body.update({"min_maf": float(min_maf), "min_depth": int(min_depth), "both_strands": bool(both_strands),
                     "min_bq": int(min_bq), "min_mapq": int(min_mapq), "mode": mode,
                     "include_duplicates": reads["include_duplicates"], "include_qcfail": reads["include_qcfail"]})
        if inserted_min_fraction is not None:
            body["inserted_min_fraction"] = float(inserted_min_fraction)
        if unknown_read_bases is not None:
            body["unknown_read_bases"] = str(unknown_read_bases)
        scan = self._post_json_or_raise(self._variants_url("/api/variants/snps", reads, genome), body)
        snps = [s for s in scan.get("snps") or []
                if (not passing_only or s.get("passes", True))
                and (kind == "all" or (kind == "snv") == (s.get("kind") == "snv"))]
        region_out = scan.get("region") or {"chrom": chrom}
        if not as_dataframe:
            return {**scan, "snps": snps}
        rows = [{**s, "dataset_id": scan.get("dataset_id"), "chrom": region_out.get("chrom", chrom),
                 "scan_key": scan.get("scan_key")} for s in snps]
        df = _ensure_pandas().DataFrame(rows, columns=list(self.VARIANT_SNP_COLUMNS))
        df.attrs["scan"] = {k: v for k, v in scan.items() if k != "snps"}
        return df

    def insertion_lens(self, ref, *, flank: Optional[int] = None, anchor: Optional[str] = None, reverse: bool = False,
                       include_putative: bool = True, include_conflicting: bool = False, include_ambiguous: bool = False,
                       tolerance: Optional[int] = None, len_min: Optional[int] = None, len_max: Optional[int] = None,
                       max_carriers: Optional[int] = None, max_reference: Optional[int] = None, consensus: bool = True,
                       include_sequences: bool = False, footprint_groups: str = "off",
                       include_duplicates: Optional[bool] = None, include_qcfail: Optional[bool] = None,
                       conflict_options: Optional[dict] = None, dataset: Optional[str] = None,
                       genome: Optional[str] = None, min_mapq: Optional[int] = None,
                       read_filters: Optional[dict] = None) -> dict:
        """One insertion's reads as the insertion lens (Variants › Inspect › Reads) shows them: carriers (CIGAR and
        clipped) and spanning reference reads in insertion-local coordinates, the consensus and its method.

        A native insertion asks ``/api/insertions/lens``; a lifted difference (a ``var-diff`` ref, or one with a
        frozen ``target`` / ``alt_bp``) asks ``/api/differences/inspect`` for its molecule calls, then
        ``/api/differences/lens`` with them, as the browser's detailed workspace does.

        Args:
            ref: A variant ref (see select_variants): e.g. an ``sv`` FeatureRef, ``{"chrom": "chr3", "pos": ...,
                "dataset": ...}`` (the cluster nearest ``pos``), or ``{"chrom", "pos", "len", "dataset"}``.
            flank: Reference flank each side (bp; the lens offers 500/1000/2000/5000; default 1000, lifted 0).
            anchor: "consensus" (default; lifted "left"), "left", "right" or "stretch": how the browser lays out
                inserts. The coordinates returned are insertion-local either way; ``view`` records the choice and the
                anchor the browser would use (consensus falls back to stretch without a consensus).
            reverse: Draw reverse-complemented (recorded in ``view``; the coordinates are not flipped).
            include_putative / include_conflicting / include_ambiguous: The lens's evidence boxes (True / False /
                False): carriers outside them are left out of ``carriers``, as the panel leaves them undrawn
                (``hidden_by_policy`` counts them). A lifted difference also judges its molecule calls by them.
            tolerance / len_min / len_max / max_carriers / max_reference / consensus / include_sequences: the
                server's parameters (defaults as the lens sends them).
            footprint_groups: "off". Nucleosome / MSP pattern groups are computed by the browser's lens: refused.
            include_duplicates / include_qcfail: Default: the client's read policy, else hidden. The policy's
                uncalled-read rule (``set_read_policy(hide_uncalled=...)``) goes with every request, as the browser
                sends it.
            dataset / genome: The dataset (default: the ref's) and its own reference, if it has one.

        Returns the server's lens payload (``cluster``, ``carriers``, ``reference``, ``consensus``, ``chrom``, ...)
        with ``view`` ({flank, anchor, effective_anchor, reversed, policy}) and ``hidden_by_policy``. The lens
        picture: lens_figure() (refused: the browser draws it).
        """
        v = self._variant_ref(ref, dataset)
        self._insertion_only(v, "The insertion lens")
        if footprint_groups not in ("off", None, "none"):
            raise NotImplementedError("Footprint groups (nucleosome / MSP pattern) are computed by the browser's lens "
                                      "(Variants › Inspect › Reads); insertion_lens() returns the reads they come from")
        lifted = v["kind"] == "var-diff"
        anchor = anchor or ("left" if lifted else "consensus")
        if anchor not in self.LENS_ANCHORS:
            raise ValueError("anchor is one of " + ", ".join(self.LENS_ANCHORS))
        flank = int(self.LENS_LIFTED_FLANK if lifted else self.LENS_DEFAULT_FLANK) if flank is None else int(flank)
        if not 0 <= flank <= 5000:
            raise ValueError("flank is 0-5000 bp")
        if not v["dataset"]:
            raise ValueError("Which dataset? Pass dataset= (or a ref with its dataset)")
        # One read snapshot (audit 63 D-8): the browser's read filters under set_read_policy and this call's values.
        reads = self._variants_reads(read_filters, include_duplicates=include_duplicates, include_qcfail=include_qcfail)
        dup, qc = reads["include_duplicates"], reads["include_qcfail"]
        if lifted:
            target = v["target"]
            query: Dict[str, Any] = {"dataset_id": v["dataset"], "chrom": v["chrom"],
                                     "start": max(0, int(target["ref_start"]) - 1000),
                                     "end": int(target["ref_end"]) + 1000, "target": target,
                                     "analysis_scope": "lifted_only"}
            inspect_body = {**query, "include_qcfail": qc, "include_duplicates": dup,
                            "include_putative": bool(include_putative), "include_conflicting": bool(include_conflicting),
                            "include_ambiguous": bool(include_ambiguous)}
            if min_mapq is not None:
                inspect_body["policy"] = {"min_mapq": int(min_mapq)}
            dv = self._dataset_span_view(v["dataset"], v["chrom"], genome)
            if dv is not None and (
                reads.get("spanning")
                or (self._browser_quality_filters_can_drop() and dv[0] <= int(target["ref_end"]) and dv[1] >= int(target["ref_start"]))
            ):
                # Propagate displayed view for Spanning and read-dropping workspace quality filters (3.2.1 parity).
                inspect_body["view"] = dv
            own = self._browser_read_scope(v["dataset"], v["chrom"])
            if own is not None:
                inspect_body["read_ids"] = sorted(map(str, own))
            hidden = self._browser_hidden_reads([v["dataset"]]).get(v["dataset"])
            if hidden:
                inspect_body["hidden_reads"] = sorted(map(str, hidden))
            st = self._browser_strands([v["dataset"]]).get(v["dataset"])
            if st:
                inspect_body["strand"] = st
            calls = self._post_json_or_raise(self._variants_url("/api/differences/inspect", reads, genome), inspect_body)
            if calls.get("status"):
                raise RuntimeError(f"{calls['status']}: {calls.get('reason')}")
            lens_body = {**query, "frozen_calls": calls, "flank": flank, "consensus": bool(consensus),
                         "include_sequences": bool(include_sequences), "include_duplicates": dup, "include_qcfail": qc}
            if max_reference is not None:
                lens_body["max_reference"] = int(max_reference)
            reply = self._post_json_or_raise(self._variants_url("/api/differences/lens", reads, genome), lens_body)
            if reply.get("status") and not reply.get("carriers"):
                raise RuntimeError(f"{reply['status']}: {reply.get('reason')}")
        else:
            params: Dict[str, Any] = {"chrom": v["chrom"], "pos": int(round(v["pos"])), "dataset_id": v["dataset"]}
            if v["len"] is not None:      # the SV cluster: as the lens opens on it (targetForCluster)
                params.update(tolerance=int(tolerance if tolerance is not None else self.LENS_DEFAULT_TOLERANCE),
                              len_min=int(len_min if len_min is not None else max(1, math.floor(v["len"] * 0.8))),
                              flank=flank)
                lm = len_max if len_max is not None else math.ceil(v["len"] * 1.2)
            else:                         # a position: the cluster nearest it
                params.update(tolerance=int(tolerance if tolerance is not None else self.LENS_DEFAULT_TOLERANCE),
                              len_min=int(len_min if len_min is not None else self.LENS_DEFAULT_MIN_LEN), flank=flank)
                lm = len_max
            params.update(reads["query"])   # the read filters, as the browser's signalFilterUrl sends them
            params.update(include_duplicates=str(dup).lower(), include_qcfail=str(qc).lower())
            if conflict_options is not None:
                params["conflict_options"] = json.dumps(conflict_options, separators=(",", ":"))
            if genome:
                params["panel_genome"] = genome
            if lm is not None:
                params["len_max"] = int(lm)
            if v["len"] is not None:
                params["ref"], params["length"] = int(round(v["ref"])), int(round(v["len"]))
            for key, value in (("max_carriers", max_carriers), ("max_reference", max_reference)):
                if value is not None:
                    params[key] = int(value)
            if not consensus:
                params["consensus"] = "false"
            if include_sequences:
                params["include_sequences"] = "true"
            site_anchor = int(round(v["ref"] if v["len"] is not None else v["pos"]))
            dv = self._dataset_span_view(v["dataset"], v["chrom"], genome)
            if dv is not None and (
                reads.get("spanning")
                or (self._browser_quality_filters_can_drop() and dv[0] <= site_anchor <= dv[1])
            ):
                # Propagate displayed view for Spanning and read-dropping workspace quality filters (3.2.1 parity).
                params["view_start"], params["view_end"] = dv
            own = self._browser_read_scope(v["dataset"], v["chrom"])
            if own is not None:
                params["read_ids"] = json.dumps(sorted(map(str, own)), separators=(",", ":"))
            # The reads hidden with Hide read in the dataset's panels (the hosted lens's hidden_reads; r3 #6).
            hidden = self._browser_hidden_reads([v["dataset"]]).get(v["dataset"])
            if hidden:
                params["hidden_reads"] = json.dumps(sorted(map(str, hidden)), separators=(",", ":"))
            st = self._browser_strands([v["dataset"]]).get(v["dataset"])
            if st:
                params["strand"] = st
            reply = self._variants_ok(self._variants_get("/api/insertions/lens", params), "The insertion lens")
        allowed = {"confirmed"} | ({"putative"} if include_putative else set()) \
            | ({"conflicting"} if include_conflicting else set()) | ({"ambiguous"} if include_ambiguous else set())
        carriers = reply.get("carriers") or []
        drawn = [c for c in carriers if not c.get("evidence_level") or c.get("evidence_level") in allowed]
        has_consensus = bool((reply.get("consensus") or {}).get("length"))   # effectiveAnchor: consensus.length
        return {**reply, "carriers": drawn, "hidden_by_policy": len(carriers) - len(drawn),
                "view": {"flank": flank, "anchor": anchor, "reversed": bool(reverse),
                         "effective_anchor": "stretch" if anchor == "consensus" and not has_consensus else anchor,
                         "policy": {"include_putative": bool(include_putative),
                                    "include_conflicting": bool(include_conflicting),
                                    "include_ambiguous": bool(include_ambiguous)},
                         "dataset": v["dataset"], "lifted": lifted}}

    def _identify_poll(self, job_id: str, timeout: float, poll: float) -> dict:
        import time
        deadline = time.monotonic() + float(timeout)
        while True:
            job = self._variants_get(f"/api/insertions/identify/jobs/{job_id}", {})
            status = job.get("status")
            if status not in ("running", "queued", "pending", None) or (status is None and job.get("success") is False):
                return job
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Identify job {job_id} is still running after {timeout:.0f} s (it keeps running on "
                                   "the server; call identify_insertion again for its result)")
            time.sleep(max(0.05, float(poll)))

    def identify_insertion(self, ref=None, *, rmsk: bool = True, dfam: bool = False, confirm: bool = False,
                           wait: bool = True, seq: Optional[str] = None, library_id: Optional[str] = None,
                           engine: str = "auto", force: bool = False, organism: Optional[str] = None,
                           genome: Optional[str] = None, timeout: float = 600, poll: float = 1.0,
                           dataset: Optional[str] = None, **lens_options) -> dict:
        """Identify an insertion (Variants › Inspect › Sequence): its consensus searched against the TE library,
        genes and the genome, locally (``/api/insertions/identify`` and its job), as the Identify tab does.

        Args:
            ref: A variant ref; its consensus comes from insertion_lens(ref, **lens_options). Or pass ``seq``.
                A graph allele (Inspect › Graph › Identify this allele): pass the ``graph-bubble`` ref with the
                allele's bases as ``seq``, as the browser sends them (its target position; length = the bases');
                a graph ref without ``seq`` is refused (the lens consensus of a dataset's reads is not the allele).
            rmsk: Name reference copies from UCSC RepeatMasker (sends hit coordinates, never the sequence, to UCSC;
                the tab's default is on).
            dfam: Also search Dfam online. That sends the sequence to dfam.org, so it is refused unless
                ``confirm=True`` (DFAM_MESSAGE); nothing is sent before the check.
            wait: Poll the job until it ends (every ``poll`` s, at most ``timeout`` s); False returns the job id.
            library_id / engine / force / organism / genome: the TE library, "auto" / "blast" / "minimap2", recompute
                (skip the server's cache), the Dfam organism, and the dataset's own reference.

        Returns ``{"status": "done" | "running" | "cancelled" | "missing" | "error", "result" (verdict, TE / gene /
        genome tables, TSD, reference copies), "job_id", "seq", "cached"}``, with ``"dfam"`` ({hits, url} or the job)
        when asked. ``status`` "missing": the server restarted and lost the job (run it again).
        """
        if dfam and confirm is not True:
            raise PermissionError(self.DFAM_MESSAGE)
        chrom = start = length = None
        graph = ref is not None and self._variant_ref(ref, dataset)["kind"] == "graph-bubble"
        if graph and seq is None:
            raise ValueError("Identify this allele works on a graph allele's bases: pass them as seq= with the "
                             "graph-bubble ref (the browser reads them from the carrying path); without seq the lens "
                             "consensus of a dataset's reads would be identified, not the graph allele")
        if seq is None:
            if ref is None:
                raise ValueError("Pass a variant ref (its lens consensus is identified) or seq=")
            lens = self.insertion_lens(ref, dataset=dataset, genome=genome, **lens_options)
            seq = (lens.get("consensus") or {}).get("seq")
            if not seq:
                raise RuntimeError("No consensus to identify for this insertion (the lens built none: too few full "
                                   "carrier sequences); pass seq= to identify a sequence of your own")
            cluster = lens.get("cluster") or {}
            chrom, start, length = lens.get("chrom"), cluster.get("ref"), cluster.get("len")
        elif ref is not None:
            v = self._variant_ref(ref, dataset)
            chrom, start, length = v["chrom"], v["ref"] if v["ref"] is not None else v["pos"], v["len"]
            if graph:
                length = len(seq)                                   # alleleLens: the allele's own length
        body: Dict[str, Any] = {"seq": seq, "chrom": chrom, "ref": start, "length": length, "rmsk": bool(rmsk),
                                "library_id": library_id, "force": bool(force)}
        if engine != "auto":
            body["engine"] = engine
        res = self._post_json_or_raise(self._genome_query("/api/insertions/identify", genome), body)
        if res.get("success") is False:
            raise RuntimeError((res.get("error") or "Could not start Identify")
                               + (" (no BLAST or minimap2 found)" if res.get("missing_tools") else ""))
        out: Dict[str, Any] = {"seq": seq, "job_id": res.get("job_id"), "cached": bool(res.get("cached"))}
        if res.get("status") == "done" and res.get("result") is not None:
            out.update(status="done", result=res["result"])
        elif not res.get("job_id"):
            raise RuntimeError("The server did not start an Identify job")
        elif not wait:
            out.update(status="running", result=None)
        else:
            job = self._identify_poll(res["job_id"], timeout, poll)
            out.update(status=job.get("status") or "error", result=job.get("result"),
                       **({"error": job["error"]} if job.get("error") else {}))
        if dfam:
            d = self._post_json_or_raise("/api/insertions/identify/dfam", {"seq": seq, "opt_in": True, "organism": organism})
            if d.get("success") is False or not d.get("job_id"):
                raise RuntimeError(d.get("error") or "Could not start the Dfam search")
            if not wait:
                out["dfam"] = {"status": "running", "job_id": d["job_id"]}
            else:
                job = self._identify_poll(d["job_id"], timeout, 2 * poll)
                r = job.get("result") or {}
                out["dfam"] = {"status": job.get("status"), "hits": r.get("hits"), "url": r.get("url"),
                               **({"error": job["error"]} if job.get("error") else {})}
        return out

    def variant_linkage(self, ref, region=None, *, include_putative: bool = True, include_conflicting: bool = False,
                        include_ambiguous: bool = False, min_maf: float = 0.1, min_depth: int = 20,
                        both_strands: bool = True, min_bq: int = 20, min_mapq: int = 0, mode: str = "auto",
                        min_reads: Optional[int] = None, read_ids: Optional[Sequence[str]] = None,
                        include_duplicates: Optional[bool] = None, include_qcfail: Optional[bool] = None,
                        conflict_options: Optional[dict] = None, dataset: Optional[str] = None,
                        genome: Optional[str] = None, as_dataframe: bool = False,
                        read_filters: Optional[dict] = None):
        """Which SNP alleles travel with an SV (the SV row's "SNP linkage", Inspect › Evidence › Linkage):
        ``/api/variants/sv_linkage``, its carriers vs its reference reads at each SNP of the region.

        Args:
            ref: An SV ref with its type and length (an ``sv`` FeatureRef, or ``{"chrom", "pos", "len", "t",
                "dataset"}``; ``t`` defaults to "I").
            region: The SNPs' region: ``"chr3:1,000-2,000"`` / a tuple; None = the browser's view when it shows the
                SV, else the SV ± LINKAGE_WINDOW (10 kb).
            include_*: The evidence policy (True / False / False, as the SVs tab).
            min_maf ... mode: the SNP scan's filters (the SNP tab's defaults). ``min_reads``: server default 10.

        Returns the server's dict (``sv``, ``counts`` carriers / reference / not_informative, ``tested``, ``linked``,
        ``snps``: per SNP the minor allele's fraction in carriers and in reference reads, ``linked``); with
        ``as_dataframe=True`` the ``snps`` rows as a DataFrame (the dict in ``df.attrs["linkage"]``).
        """
        v = self._variant_ref(ref, dataset)
        if v["kind"] in ("var-snp", "var-diff"):
            raise ValueError("variant_linkage takes an SV (an sv ref or {'chrom', 'pos', 'len', 't', 'dataset'}); "
                             "a lifted difference's molecule calls: insertion_lens() on its ref")
        if v["len"] is None:
            raise ValueError("variant_linkage needs the SV's length: an sv ref id '<I|D>:<ref>:<len>' or 'len'")
        t, sv_ref, sv_len = v["t"] or "I", int(v["ref"]), int(v["len"])
        sv_end = sv_ref + (sv_len if t == "D" else 1)
        if region is None:
            # (the dataset's own panel view first, as the browser's linkage reads it: Spanning reads only is judged on
            # the view the reads are displayed in, never the main one; G7 #8)
            dv = (self._browser_variants_state() or {}).get("dataset_views") if v.get("dataset") else None
            own_view = dv.get(str(v["dataset"])) if isinstance(dv, dict) else None
            if isinstance(own_view, dict) and own_view.get("end") is not None \
                    and self._canonical_chrom(own_view.get("chrom")) == self._canonical_chrom(v["chrom"]) \
                    and int(own_view["start"]) <= sv_ref and int(own_view["end"]) >= sv_end:
                region = (str(own_view["chrom"]), int(own_view["start"]), int(own_view["end"]))
        if region is None:
            try:
                view = self.get_region() or {}
                if str(view.get("chrom")) == str(v["chrom"]) and int(view["start"]) <= sv_ref and int(view["end"]) >= sv_end:
                    region = (view["chrom"], int(view["start"]), int(view["end"]))
            except Exception:
                region = None
            if region is None:
                region = (v["chrom"], max(0, sv_ref - self.LINKAGE_WINDOW), sv_end + self.LINKAGE_WINDOW)
        chrom, start, end = self._variants_region(region)
        reads = self._variants_reads(read_filters, include_duplicates=include_duplicates, include_qcfail=include_qcfail)
        body: Dict[str, Any] = {"dataset_id": v["dataset"], "chrom": chrom, "start": int(math.floor(start)),
                                "end": int(math.ceil(end))}
        if read_ids is not None:
            body["read_ids"] = [str(x) for x in read_ids]
        else:
            # The dataset's displayed reads, as the browser's linkage asks (its panel subset on this chromosome; G6 #13)
            own = self._browser_read_scope(v["dataset"], chrom) if v.get("dataset") else None
            if own is not None:
                body["read_ids"] = sorted(map(str, own))
        hidden = self._browser_hidden_reads([v["dataset"]]).get(v["dataset"]) if v.get("dataset") else None
        if hidden:
            body["hidden_read_ids"] = hidden
        if v.get("dataset") and (st := self._browser_strands([v["dataset"]]).get(v["dataset"])):
            body["strand"] = st                    # (a strand panel's reads only; 3.1.4 merge Codex #5)
        body.update({"min_maf": float(min_maf), "min_depth": int(min_depth), "both_strands": bool(both_strands),
                     "min_bq": int(min_bq), "min_mapq": int(min_mapq), "mode": mode,
                     "include_duplicates": reads["include_duplicates"], "include_qcfail": reads["include_qcfail"],
                     "t": t, "ref": sv_ref, "len": sv_len})
        if conflict_options is not None:
            body["conflict_options"] = conflict_options
        body.update({"include_conflicting": bool(include_conflicting), "include_putative": bool(include_putative),
                     "include_ambiguous": bool(include_ambiguous)})
        if min_reads is not None:
            body["min_reads"] = int(min_reads)
        reply = self._post_json_or_raise(self._variants_url("/api/variants/sv_linkage", reads, genome), body)
        if not as_dataframe:
            return reply
        df = _ensure_pandas().DataFrame(reply.get("snps") or [],
                                        columns=["id", "pos", "alleles", "carriers", "reference", "diff", "linked"])
        df.attrs["linkage"] = {k: val for k, val in reply.items() if k != "snps"}
        return df

    def open_alt_allele(self, ref, *, include_reference: bool = False, flank: Optional[int] = None,
                        max_carriers: Optional[int] = None, include_duplicates: Optional[bool] = None,
                        include_qcfail: Optional[bool] = None, dataset: Optional[str] = None,
                        enable_preview: bool = False, read_filters: Optional[dict] = None) -> dict:
        """Build (or reuse) an insertion's alt-allele dataset: its carriers re-aligned onto flank + insert consensus
        + flank (``/api/alt_allele/open``, as Inspect › Reads "Open as a panel (insert expanded)" does). The server
        adds the dataset; the open browser shows it as a panel when you open it there.

        Alt-allele panels are a Preview feature: with Preview features off this is refused
        (ALT_ALLELE_PREVIEW_MESSAGE) unless ``enable_preview=True``, which turns them on as Settings does.

        Args:
            ref: An insertion ref (an ``sv`` FeatureRef, or ``{"chrom", "pos", "len", "dataset"}``).
            include_reference: Also place the reference reads (the panel's "Include reference reads").
            flank / max_carriers: The server's defaults unless given.
            include_duplicates / include_qcfail: Default: the client's read policy, else hidden; its uncalled-read
                rule (``set_read_policy(hide_uncalled=...)``) goes with the request, as the browser sends it.

        Returns ``{"dataset", "genome", "genome_key", "locus", "layout", "alt_allele", "built"}``.
        """
        v = self._variant_ref(ref, dataset)
        self._insertion_only(v, "An alt-allele panel")
        if v["kind"] == "var-diff":
            raise ValueError("Alt-allele panels re-align a BAM's carriers; a lifted dataset's difference: "
                             "insertion_lens() (its detailed workspace)")
        prefs = self._get("/api/preferences/analysis") or {}
        if prefs.get("show_preview_features") is not True:
            if not enable_preview:
                raise RuntimeError(self.ALT_ALLELE_PREVIEW_MESSAGE)
            self._variants_put("/api/preferences/analysis", {"show_preview_features": True})
        reads = self._variants_reads(read_filters, include_duplicates=include_duplicates, include_qcfail=include_qcfail)
        body: Dict[str, Any] = {"dataset_id": v["dataset"], "chrom": v["chrom"]}
        if v["len"] is not None:
            body.update(ref=int(v["ref"]), length=int(v["len"]))
        body["pos"] = int(v["pos"])
        body["include_reference"] = bool(include_reference)
        if flank is not None:
            body["flank"] = int(flank)
        if max_carriers is not None:
            body["max_carriers"] = int(max_carriers)
        body.update(include_duplicates=reads["include_duplicates"], include_qcfail=reads["include_qcfail"])
        own = self._browser_read_scope(v["dataset"], v["chrom"])
        if own is not None:
            body["read_ids"] = sorted(map(str, own))
        hidden = self._browser_hidden_reads([v["dataset"]]).get(v["dataset"])
        if hidden:
            body["hidden_reads"] = sorted(map(str, hidden))
        st = self._browser_strands([v["dataset"]]).get(v["dataset"])
        if st:
            body["strand"] = st
        site_anchor = int(v["ref"] if v["len"] is not None else v["pos"])
        dv = self._dataset_span_view(v["dataset"], v["chrom"])
        if dv is not None and (
            reads.get("spanning")
            or (self._browser_quality_filters_can_drop() and dv[0] <= site_anchor <= dv[1])
        ):
            body["view"] = dv
        return self._variants_ok(self._post_json_or_raise(self._variants_url("/api/alt_allele/open", reads), body),
                                 "The alt-allele panel")

    def _variant_selection_item(self, ref, dataset: Optional[str]) -> dict:
        if hasattr(ref, "to_dict") and not isinstance(ref, dict):
            ref = ref.to_dict()
        r = dict(ref) if isinstance(ref, dict) else ref
        if isinstance(r, dict):
            for camel, snake in (("datasetId", "dataset_id"), ("hubHit", "hub_hit"), ("setId", "set_id"), ("hitId", "hit_id")):
                if camel in r and snake not in r:
                    r[snake] = r.pop(camel)
            if r.get("kind") in self.VARIANT_REF_KINDS and r.get("source") and r.get("id"):
                return {k: val for k, val in r.items() if val is not None}          # a FeatureRef as it is
        v = self._variant_ref(r, dataset)
        row = v["row"]
        if row.get("set_id") and row.get("hit_id") and not row.get("kind"):
            return row                                                               # a hub hit
        if v["kind"] == "sv":
            if v["len"] is None:
                raise ValueError("An SV to select needs its length: {'chrom', 'pos', 'len', 't', 'dataset'}")
            if not v["dataset"]:
                raise ValueError("An SV is selected per dataset: pass its dataset")
            t = v["t"] or "I"
            item = {"kind": "sv", "source": v["dataset"], "id": f"{t}:{v['ref']}:{v['len']}", "dataset_id": v["dataset"],
                    "chrom": v["chrom"], "start": v["ref"], "end": v["ref"] + (v["len"] if t == "D" else 1),
                    "label": f"{'+' if t == 'I' else '−'}{v['len']:,} bp"}
            shape = row.get("svShape") or row.get("sv_shape")
            if isinstance(shape, dict):
                item["sv_shape"] = shape        # a replacement's geometry goes with it (Codex audit 63 D-13)
            return item
        if v["kind"] == "var-snp":
            ds, scan_key, chrom = v["dataset"], row.get("scan_key"), v["chrom"]
            if not (ds and scan_key and chrom and row.get("id")):
                raise ValueError("A SNP to select is a scan_snps() row (its dataset_id, chrom, scan_key and id)")
            n, k = int(row.get("length") or 0), row.get("kind")
            end = v["pos"] + (n if k == "del" else 0 if k == "ins" else 1)
            alleles = list(row.get("alleles")) if row.get("alleles") is not None else None
            set_id, hit_id = f"browser:snp:{ds}:{scan_key}", f"snp:{ds}:{chrom}:{row['id']}"
            label = f"{'/'.join(map(str, alleles))} @ {v['pos'] + 1}" if alleles and len(alleles) == 2 else str(row["id"])
            # A complete FeatureRef with its hub hit and state spec, as Find's rowRef makes it (audit 63 D-25): the
            # browser selects it whether or not it has this scan itself (a scan run here, with Auto off, is the
            # server's, not the tab's), so a replacement never leaves the previous selection in place.
            spec: Dict[str, Any] = {"kind": "snp", "alleles": alleles or [], "variantKind": k or "snv",
                                    "length": n or 1}
            if row.get("alt") is not None:
                spec["alt"] = row["alt"]
            parsed = self._parse_snp_id(str(row["id"]))
            inserted = row.get("inserted") or (parsed or {}).get("inserted")
            if inserted:
                spec["inserted"] = inserted
            hub_hit = {"setId": set_id, "hitId": hit_id, "typeId": "var.snp", "chrom": chrom, "start": v["pos"],
                       "end": end, "anchor": v["pos"], "hasStates": bool(alleles), "stateSpec": spec, "datasets": [ds],
                       "label": label}
            return {"kind": "var-snp", "source": set_id, "id": hit_id, "dataset_id": ds, "chrom": chrom,
                    "start": v["pos"], "end": end, "label": label, "colour": "#e11d48", "hub_hit": hub_hit}
        if v["kind"] == "var-diff":
            if not (v["dataset"] and v["id"]):
                raise ValueError("A lifted difference to select needs its dataset and id")
            t = v["target"]
            return {"set_id": f"browser:diff:{v['dataset']}", "hit_id": str(v["id"]), "type_id": "var.diff",
                    "chrom": v["chrom"], "start": int(t["ref_start"]), "end": int(t["ref_end"])}
        raise ValueError("A graph bubble to select is its FeatureRef or hub hit (get_feature_selection(), query_hits())")

    def select_variants(self, refs, *, mode: str = "replace", dataset: Optional[str] = None,
                        wait: Optional[float] = None) -> dict:
        """Select variants in the open browser's one selection (``select_classes`` with variant refs: kinds ``sv``,
        ``var-snp``, ``var-diff``, ``graph-bubble``), as ticking Find rows does; Genotype, Compare and the hub read it.

        ``refs``: one ref or a list (a DataFrame's rows too, e.g. scan_snps()): FeatureRefs (kind, source, id; from
        get_feature_selection()), hub hits (set_id, hit_id; query_hits() rows), scan_snps() rows, simple SVs
        ``{"chrom", "pos", "len", "t", "dataset"}`` and lifted differences ``{"dataset", "id", "chrom",
        "ref_start", "ref_end", "alt_bp"}``. A scan_snps() row is sent as a complete FeatureRef (its hub hit and
        per-read state spec), so the browser selects it even when it has not run that scan itself. A difference is
        found among the browser's hub sets (a lifted dataset's Differences in view); one it does not list is counted
        in ``get_feature_selection()["unresolved"]``, and a replacement none of whose refs resolve clears the
        selection rather than leaving the previous one active. ``mode``: "replace", "add" or "remove".

        With a browser tab connected it waits up to ``wait`` seconds (default GENOTYPE_OP_WAIT) for the tab to apply
        the change (audit 63 Codex m2 #13) and returns ``status`` "applied" with ``selected`` (refs now selected) and
        ``unresolved``, or "queued" (the tab has not answered: genotype_groups() on the selection then refuses until
        it does, rather than read the previous selection). With no tab (a headless server) the change is only
        queued."""
        import time
        import uuid
        if mode not in ("replace", "add", "remove"):
            raise ValueError("mode is 'replace', 'add' or 'remove'")
        if hasattr(refs, "to_dict") and hasattr(refs, "columns"):
            refs = refs.to_dict("records")
        if isinstance(refs, dict):
            refs = [refs]
        items = [self._variant_selection_item(r, dataset) for r in refs or []]
        op_id = uuid.uuid4().hex
        # (marked a variant change, an empty one too: the tab then clears the SNP channel's ticks, G3 #20)
        reply = self._post("/api/jupyter/settings", {"feature_selection": {"mode": mode, "refs": self._selection_items(items),
                                                                           "op_id": op_id, "variants": True}})
        out = dict(reply) if isinstance(reply, dict) else {"reply": reply}
        out["op_id"] = op_id
        # Pending before any return: a queued change keeps Genotype on the selection from reading the previous one
        # (G3 #20: the no-tab branch returned first).
        self._pending_selection = op_id
        if not self._browser_variants_state() and not (self._settings_snapshot().get("hub") or {}):
            out["status"] = "queued"
            return out
        deadline = time.monotonic() + float(self.GENOTYPE_OP_WAIT if wait is None else wait)
        while True:
            ack = self._selection_ack(op_id)
            if ack is not None:
                self._pending_selection = None
                return {**out, "status": "applied", "selected": ack.get("selected"), "unresolved": ack.get("unresolved")}
            if time.monotonic() >= deadline:
                out["status"] = "queued"
                return out
            time.sleep(0.25)

    def _selection_ack(self, op_id: str) -> Optional[dict]:
        sel = (self._settings_snapshot().get("hub") or {}).get("selection")
        if not isinstance(sel, dict):
            return None
        # the last op, or one of the tab's recent ones (another notebook may have changed it since: G3 #20)
        for op in [sel.get("op"), *(sel.get("ops") or [])]:
            if isinstance(op, dict) and op.get("op_id") == op_id:
                return op
        return None

    def _selection_settled(self) -> None:
        """Genotype on the selection reads the browser's: a select_variants the tab has not applied yet would leave it
        reading the previous selection (audit 63 Codex m2 #13). Waits up to GENOTYPE_OP_WAIT, then refuses."""
        import time
        pending = getattr(self, "_pending_selection", None)
        if not pending:
            return
        deadline = time.monotonic() + float(self.GENOTYPE_OP_WAIT)
        while self._selection_ack(pending) is None:
            if time.monotonic() >= deadline:
                raise RuntimeError("The browser has not applied the last select_variants() yet: its Genotype would read "
                                   "the previous selection. Pass refs=[...] or retry once the tab is open.")
            time.sleep(0.25)
        self._pending_selection = None

    # Variants › Compare (V6): services/variant_quant.py's options (the graph card's tunables + the lens caps).
    VARIANT_QUANT_OPTIONS = ("part", "flank", "junction", "margin", "spanning", "opening_bp", "axis", "interior_bins",
                             "flank_bins", "size_from", "size_to", "max_carriers", "max_reference")
    VARIANT_QUANT_GRAPH_REFUSAL = "carriers vs non-carriers on graph bounds: insertions only in this release"

    def quantify_variant(self, ref, part: str = "interior", comparison: str = "carriers-datasets",
                         measures: Optional[Sequence[str]] = None, datasets: Optional[Sequence[Any]] = None, *,
                         genotype_refs: Optional[Sequence[dict]] = None, policy: Optional[dict] = None,
                         conflict_options: Optional[dict] = None, seed: Optional[int] = None, out_tsv: Optional[str] = None,
                         **options) -> dict:
        """Variants › Compare: a native SV's or lift difference's carriers vs non-carriers, the table the docked card
        shows (``quantify_window(bounds={'variant': ...})``: the server's units, the engine's Python twin, the same
        Wilson / bootstrap intervals and seeds).

        Args:
            ref: A variant ref (see select_variants): an ``sv`` FeatureRef or ``{"chrom", "pos", "len", "t",
                "dataset"}``, or a lifted difference (``var-diff``, or ``{"dataset", "chrom", "ref_start", "ref_end",
                "alt_bp", "id"}``). A graph insertion is quantified with ``quantify_window(bounds={'graph': ...})``;
                graph deletions and replacements are refused.
            part: "interior" (carriers on the alt-allele axis: each read's own inserted bases; non-carriers at the
                junction), "site", "junction" or "flanks". A deletion has no interior: "junction" or "flanks".
            comparison: "carriers-datasets" (default), "carriers", "genotype-datasets" (the genotype groups of
                ``genotype_refs``, as /api/variants/genotype takes them, with Genotype's source, partial and min
                fraction: the open panel's, else the defaults; ``genotype_source`` / ``genotype_partial`` /
                ``genotype_min_fraction`` override). The groups are Genotype's own: its view (``genotype_region``,
                default the browser's), each dataset's read scope, the panel's SNP filters and phasing, as
                genotype_groups() reads them; a variant of another chromosome than that view is refused) or
                "datasets".
            measures: Default ["graph:opening", "layer:fire", "layer:nuc"] (also "layer:tf", "layer:m6a", "size:band").
            datasets: Dataset ids (or ``{"dataset_id", "sv" | "target"}``) to compare; default as the browser's
                Compare pools them: the ref's dataset, then Find's pool on its reference (no browser: the ref's dataset).
            policy: The evidence policy (``{"includePutative": True, ...}``); default the open panel's, as Compare
                sends it (duplicates and QC-fail reads as the client's read policy shows them).
            conflict_options: The SV clip-conflict options; default the browser's (get_variants_state()).
            options: ``min_footprints`` (-1: all reads, including uncalled) and ``read_filters`` (as scan_snps;
                default the open browser's read filters under set_read_policy), ``flank`` (500), ``junction`` (150),
                ``margin`` (50), ``spanning`` (default: the read filters' Spanning reads only, else False), ``opening_bp`` (150), ``axis``, ``interior_bins``,
                ``flank_bins``, ``size_from``, ``size_to``, ``max_carriers`` (500), ``max_reference`` (500).

        Returns the server's payload with ``result`` (cells, groups, tests), ``tsv``, ``header``, ``counts``,
        ``notes`` and the ``profile`` along the variant.
        """
        g_opts = {k: options.pop(k, None) for k in ("genotype_source", "genotype_partial", "genotype_min_fraction",
                                                    "genotype_region")}
        # The read filters (audit 63 D-8): Min footprints as quantify_window() takes it (-1: all reads, including
        # uncalled), the others as read_filters={...}; default the open browser's under set_read_policy.
        min_footprints = options.pop("min_footprints", None)
        read_filters = options.pop("read_filters", None)
        variant = dict(ref=ref, part=part, **options)
        if read_filters is not None:
            variant["read_filters"] = dict(read_filters)
        if datasets is not None:
            variant["datasets"] = list(datasets)
        if genotype_refs is None and comparison == "genotype-datasets" \
                and self._genotype_options(None, None, None, g_opts["genotype_source"])["source"] != "selected":
            # HP tags, informative SNPs and haplotypes need no selected variants (CompareTab genotypeWhy; G4 #13)
            genotype_refs = []
        if genotype_refs is not None:
            # As the card sends it: the refs plus Genotype's source, partial and min fraction (the open panel's, else
            # the Genotype defaults; genotype_source= / genotype_partial= / genotype_min_fraction= override).
            # Genotype's own request is built once the compared datasets and read filters are known (Codex audit 63
            # D-12: CompareTab sends genotypeBody with Genotype's view, read scope, SNP filters and phasing).
            variant["genotype"] = {"refs": list(genotype_refs), "_as_genotype": {
                "source": g_opts["genotype_source"], "partial": g_opts["genotype_partial"],
                "min_fraction": g_opts["genotype_min_fraction"], "region": g_opts["genotype_region"]}}
        if policy is not None:
            variant["policy"] = dict(policy)
        if conflict_options is not None:
            variant["conflict_options"] = dict(conflict_options)
        return self.quantify_window(bounds={"variant": variant}, measures=measures, comparison=comparison, seed=seed,
                                    out_tsv=out_tsv, min_footprints=min_footprints)

    def _quant_ref_of_aliases(self, row: dict, chrom, order=("target", "sv")) -> Optional[dict]:
        """A Find row's comparable alias as a /api/variants/quantify ref, in ``order`` (a lift difference first for a
        SNP-only subject; a row with a native SV is that SV first, as the browser's rowRef: G7 #13)."""
        al = self._compare_aliases(row)
        for want in order:
            for ds, a in al.items():
                if want == "target" and "target" in a:
                    return {"kind": "difference", "chrom": chrom, "dataset_id": ds, "target": a["target"],
                            "id": str(a["target"].get("target_id"))}
                if want == "sv" and "sv" in a:
                    sv = a["sv"]
                    return {"kind": "sv", "chrom": chrom, "dataset_id": ds, "sv": sv, "id": f"{sv['t']}:{sv['ref']}:{sv['len']}"}
        return None

    def _variant_quant_ref(self, ref) -> dict:
        """The /api/variants/quantify ref of a variant ref (refusing what Compare does not take)."""
        if isinstance(ref, dict) and (ref.get("kind") == "graph-bubble" or str(ref.get("set_id") or ref.get("setId") or "").startswith("browser:graph:")):
            start, end = ref.get("start"), ref.get("end")
            if start is not None and end is not None and int(end) > int(start):
                raise NotImplementedError(self.VARIANT_QUANT_GRAPH_REFUSAL)
            raise ValueError("A graph insertion is quantified on graph bounds: quantify_window(bounds={'graph': "
                             "{'feature': <id from graph_features()>, 'part': ...}})")
        # A find_variants row itself (its kind is the variant's: ins, del, ...): its comparable alias, as the row
        # menu's Compare (Codex audit 63 G6 #18), before the variant-ref check that only takes refs.
        row0 = ref.to_dict() if hasattr(ref, "to_dict") and not isinstance(ref, dict) else ref
        if isinstance(row0, dict) and row0.get("variantKey") and isinstance(row0.get("aliases"), list):
            has_sv = any(isinstance(a, dict) and a.get("source") == "sv" for a in row0["aliases"])
            got = self._quant_ref_of_aliases(row0, row0.get("chrom"), ("sv", "target") if has_sv else ("target", "sv"))
            if got is not None:
                return got
        v = self._variant_ref(ref)
        if v["kind"] == "var-snp":
            # A Find row seen as a SNP call and as a lift difference or SV: Compare takes the source it can compare
            # (compareModel.ts compareSubject; Codex audit 63 M1 #18), by the row's per-dataset rules.
            row = v["row"] or {}
            pooled = row.get("pooled_hit") or row.get("pooledHit") or {}
            by = (pooled.get("stateSpec") or {}).get("byDataset") if isinstance(pooled, dict) else None
            for ds, sub in (by or {}).items() if isinstance(by, dict) else ():
                if isinstance(sub, dict) and sub.get("kind") == "difference" and isinstance(sub.get("target"), dict):
                    return {"kind": "difference", "chrom": v["chrom"] or pooled.get("chrom"), "dataset_id": ds, "target": sub["target"],
                            "id": str(sub.get("item_id") or sub["target"].get("target_id"))}
            for ds, sub in (by or {}).items() if isinstance(by, dict) else ():
                if isinstance(sub, dict) and sub.get("kind") == "sv" and sub.get("t") in ("I", "D") and sub.get("length") \
                        and sub.get("start") is not None:
                    sv = {"t": sub["t"], "ref": int(sub["start"]), "len": int(sub["length"]),
                          **({"end": int(sub["ref_end"])} if sub.get("ref_end") is not None else {})}
                    return {"kind": "sv", "chrom": v["chrom"] or pooled.get("chrom"), "dataset_id": ds, "sv": sv,
                            "id": f"{sv['t']}:{sv['ref']}:{sv['len']}"}
            # ... else its Find row's aliases (a find_variants row) or a handed-off hit (hub_hit), as the footer's
            # Compare resolves the selected SNP's row (G5 #22).
            if not by:
                got = self._quant_ref_of_aliases(row, v["chrom"] or row.get("chrom"))
                if got is not None:
                    return got
            raise ValueError("Compare takes SVs and lift differences; a SNP's reads by allele: genotype_groups() / "
                             "the browser's Variants › Genotype")
        if v["kind"] == "var-diff":
            return {"kind": "difference", "chrom": v["chrom"], "dataset_id": v["dataset"], "target": v["target"],
                    "id": str(v["id"] or v["target"].get("target_id"))}
        if v["t"] is None or v["len"] is None:
            raise ValueError("An SV to compare needs its type and length: {'chrom', 'pos', 'len', 't', 'dataset'} "
                             "(or an sv FeatureRef)")
        sv = {"t": v["t"], "ref": int(v["ref"]), "len": int(v["len"])}
        # compareModel.ts: a shaped SV (a replacement, either classification) sends end, ref_len and alt_len; a
        # deletion its own end (Codex audit 63 D-13)
        row = v["row"] or {}
        shape = row.get("svShape") or row.get("sv_shape")
        ref_end = self._sv_ref_end(v)
        if isinstance(shape, dict) and all(isinstance(shape.get(k), (int, float)) for k in ("ref_len", "alt_len")):
            sv.update(end=int(ref_end), ref_len=int(shape["ref_len"]), alt_len=int(shape["alt_len"]))
        elif v["t"] == "D" and ref_end is not None:
            sv["end"] = int(ref_end)
        return {"kind": "sv", "chrom": v["chrom"], "dataset_id": v["dataset"], "sv": sv, "id": f"{v['t']}:{sv['ref']}:{sv['len']}"}

    def _compare_aliases(self, raw) -> dict:
        """{dataset: {"sv": ...} | {"target": ...}}: a Find row's per-dataset aliases (compareModel.ts aliasesOfRow),
        from its ``aliases`` (a find_variants row) or its pooled hit's per-dataset rules (a selected Find ref)."""
        if hasattr(raw, "to_dict") and not isinstance(raw, dict):
            raw = raw.to_dict()
        if not isinstance(raw, dict):
            return {}
        # The pooled hit's per-dataset rules first (complete geometry, frozen targets); a row's own aliases fill the
        # datasets it does not name. A selected browser ref carries both: its compact aliases never replace or hide
        # the hit's rules (Codex audit 63 G6 #12).
        out: dict = {}
        hit = self._nested_find_hit(raw)
        by = ((hit or {}).get("stateSpec") or {}).get("byDataset")
        for ds, sub in (by.items() if isinstance(by, dict) else []):
            if not isinstance(sub, dict):
                continue
            if sub.get("kind") == "difference" and isinstance(sub.get("target"), dict):
                out[ds] = {"target": sub["target"]}
            elif sub.get("kind") == "sv" and sub.get("t") in ("I", "D") and sub.get("length") and sub.get("start") is not None:
                # (an insertion rule with a reference end is a replacement: its span is kept, as ref_len, so the
                # carrier classifier reads it; G8 #3)
                rep = sub["t"] == "I" and sub.get("ref_end") is not None and int(sub["ref_end"]) > int(sub["start"])
                out[ds] = {"sv": {"t": sub["t"], "ref": int(sub["start"]), "len": int(sub["length"]),
                                  **({"end": int(sub["ref_end"])} if sub.get("ref_end") is not None else {}),
                                  **({"ref_len": int(sub["ref_end"]) - int(sub["start"])} if rep else {})}}
        aliases = raw.get("aliases")
        for a in (aliases if isinstance(aliases, list) else []):
            ds = a.get("dataset") if isinstance(a, dict) else None
            if not isinstance(ds, str) or ds in out:
                continue
            if a.get("source") == "sv" and a.get("t") in ("I", "D") and a.get("ref") is not None and a.get("len") is not None:
                out[ds] = {"sv": {"t": a["t"], "ref": int(a["ref"]), "len": int(a["len"]),
                                  **{k: int(a[k]) for k in ("end", "ref_len", "alt_len") if isinstance(a.get(k), (int, float))}}}
            # (a difference the pooled rules do not cover, e.g. past Find's count budget: its own alias, G7 #11)
            elif a.get("source") == "diff":
                target = a.get("target") if isinstance(a.get("target"), dict) else {
                    "target_id": str(a.get("id") or raw.get("variantKey")), "revision": 1, "target_type": "geometry",
                    "chrom": raw.get("chrom"), "ref_start": raw.get("start"), "ref_end": raw.get("end"),
                    "alt_bp": int(a.get("alt_bp") or 0)}
                out[ds] = {"target": target}
        return out

    def _quantify_variant(self, bounds: dict, measures, comparison, seed, q: dict, out_tsv,
                          min_footprints: Optional[int] = None) -> dict:
        b = bounds.pop("variant")
        if bounds:
            raise ValueError("Variant bounds take only 'variant': {'ref', 'part', ...}; got also " + ", ".join(sorted(bounds)))
        if not isinstance(b, dict) or "ref" not in b:
            raise ValueError("bounds={'variant': {'ref': <variant ref>, 'part': 'interior' | 'site' | 'junction' | 'flanks', ...}}")
        b = dict(b)
        raw_ref = b.pop("ref")
        ref = self._variant_quant_ref(raw_ref)
        datasets, genotype, policy = b.pop("datasets", None), b.pop("genotype", None), b.pop("policy", None)
        reads = self._variants_reads(b.pop("read_filters", None), policy=policy, min_footprints=min_footprints)
        conflicts = self._browser_conflict_options(b.pop("conflict_options", None))
        unknown = sorted(set(b) - set(self.VARIANT_QUANT_OPTIONS))
        if unknown:
            raise ValueError("Unknown option(s): " + ", ".join(unknown) + " (options: " + ", ".join(self.VARIANT_QUANT_OPTIONS) + ")")
        options = {k: v for k, v in b.items() if v is not None}
        if "spanning" not in options:
            options["spanning"] = bool(reads["spanning"])
        body: Dict[str, Any] = {"ref": ref, "options": options, "compute": True,
                                "comparison": comparison or q.pop("comparison", None) or "carriers-datasets"}
        if datasets is None and ref.get("dataset_id"):
            # compareModel.ts compareDatasets: the subject's dataset, then Find's pool on its reference (G3 #14)
            _g, pooled = self._browser_pool(ref["dataset_id"], "find")
            ids = list(dict.fromkeys([ref["dataset_id"], *(pooled or [])]))
            # ... each with its own alias of the variant (the Find row's SV cluster or lift difference), as the
            # browser's Compare sends them (compareDatasets; Codex audit 63 G5 #13).
            aliases = self._compare_aliases(raw_ref)
            datasets = [dict({"dataset_id": ds}, **aliases[ds]) if ds in aliases and ds != ref["dataset_id"] else ds for ds in ids]
        elif datasets is not None:
            # (named datasets as bare ids get the same per-dataset aliases; a dict the caller gives is kept: G7 #10)
            aliases = self._compare_aliases(raw_ref)
            datasets = [dict({"dataset_id": ds}, **aliases[ds]) if isinstance(ds, str) and ds in aliases and ds != ref.get("dataset_id")
                        else ds for ds in datasets]
        body["datasets"] = list(datasets) if datasets is not None else None
        if body["datasets"] is None:
            raise ValueError("Which dataset? Pass datasets= (or a ref with its dataset)")
        if isinstance(genotype, dict) and "_as_genotype" in genotype:
            g = dict(genotype)
            o = g.pop("_as_genotype") or {}
            region = o.get("region")
            # The subject's reference: a panel genome's pool reads in its own panel view, never the main one
            # (genotypeReadScope; Codex audit 63 G4 #6).
            sub_genome = self._browser_pool(ref.get("dataset_id"), "find")[0] if ref.get("dataset_id") else None
            if region is None and sub_genome:
                region = self._browser_pool_view(sub_genome)
            if region is None and not sub_genome:
                try:
                    region = self.get_region()
                except Exception:  # noqa: BLE001 - no browser: the subject's window (the server's, 3.2.1 V6)
                    region = None
            ids = [d if isinstance(d, str) else d.get("dataset_id") for d in body["datasets"]]
            # One request either way (G3 #12): with no view the server reads the subject's window, so the request
            # is built on the subject's chromosome (its SNP filters, read scope and phasing) and its view left out.
            full, _title = self._genotype_request(g["refs"], o.get("source"), o.get("partial"), o.get("min_fraction"),
                                                  None, policy, ids, region if region is not None else (ref["chrom"], 0, 1),
                                                  None, None, None, reads)
            # (the source's own pool, as genotypeSourcePool: haplotypes from lifted datasets, HP tags and informative
            # SNPs from aligned ones; G5 #17)
            src = o.get("source") or "selected"
            if src in ("haplotype", "hp", "informative"):
                try:
                    loaded = self.get_datasets() or []
                except Exception:  # noqa: BLE001 - no dataset list: every compared dataset as aligned
                    loaded = []
                lifted = {d.get("id") for d in loaded if isinstance(d, dict) and d.get("data_type") == "bam_livelift"}
                full["datasets"] = [d for d in ids if (d in lifted) == (src == "haplotype")]
                if not full["datasets"]:
                    raise ValueError("Haplotype groups come from a lifted dataset: none is compared here." if src == "haplotype"
                                     else "HP tags and informative SNPs are read from an aligned BAM: none is compared here.")
            else:
                full.pop("datasets", None)
            full.pop("_panel_genome", None)
            if region is None:
                for k in ("chrom", "start", "end"):
                    full.pop(k, None)
            genotype = full
        if genotype is not None:
            # (Compare's conflict rules, its own or the browser's, are the genotype's too: the nested ones win on the
            # server, so one resolved policy goes to both, G3 #12)
            if conflicts is not None and isinstance(genotype, dict):
                genotype = dict(genotype, conflict_options=conflicts)
            body["genotype"] = genotype
        # The reads hidden with Hide read in the compared datasets' panels (compareModel.ts variantQuantBody, Codex
        # audit 63 D-19): never measured while hidden.
        ids = {d if isinstance(d, str) else d.get("dataset_id") for d in body["datasets"]}
        hidden = self._browser_hidden_reads(ids)
        if hidden:
            body["hidden_reads"] = hidden
        # Each compared dataset's displayed reads, measured in every comparison (CompareTab read_ids, G3 #13).
        single = len(ids) == 1
        scoped = {ds: r for ds in ids if ds and (r := self._browser_read_scope(ds, ref.get("chrom"), single)) is not None}
        if scoped:
            body["read_ids"] = {k: [str(x) for x in v] for k, v in scoped.items()}
        strands = self._browser_strands(ids)
        if strands:
            body["strands"] = strands
        # Each compared dataset's displayed view (for Spanning reads only and read-dropping workspace quality filters).
        sv_info = ref.get("sv") or ref.get("target") or {}
        anchor_lo = sv_info.get("ref", sv_info.get("ref_start"))
        anchor_hi = sv_info.get("end", sv_info.get("ref_end", anchor_lo))
        q_drops = self._browser_quality_filters_can_drop()
        views = {}
        if reads.get("spanning") or q_drops:
            for ds in sorted(d for d in ids if d):
                try:
                    g = self._browser_pool(ds, "find")[0]
                except Exception:  # noqa: BLE001 - no pool: the main view
                    g = None
                dv = self._dataset_span_view(ds, ref.get("chrom"), g)
                if dv is not None and (
                    reads.get("spanning")
                    or anchor_lo is None
                    or (dv[0] <= int(anchor_hi if anchor_hi is not None else anchor_lo) and dv[1] >= int(anchor_lo))
                ):
                    views[ds] = dv
        if views:
            body["views"] = views
        # Compare's policy and conflict settings (CompareTab: the panel's effective policy, svConflictOptions).
        body["policy"] = self._browser_evidence_policy(policy, reads)
        if conflicts is not None:
            body["conflict_options"] = conflicts
        if measures is not None:
            body["measures"] = [measures] if isinstance(measures, str) else list(measures)
        q.pop("bounds", None)
        if seed is not None:
            q["seed"] = int(seed)
        body["spec"] = q
        # On the subject's panel's own reference (compareModel.ts fetchVariantQuant, G3 #14).
        genome = self._browser_pool(ref.get("dataset_id"), "find")[0] if ref.get("dataset_id") else None
        reply = self._post_json_or_raise(self._variants_url("/api/variants/quantify", reads, genome), body)
        if out_tsv:
            with open(out_tsv, 'w', encoding='utf-8') as handle:
                handle.write(reply['tsv'] + "\n")
        return reply

    def lens_figure(self, *args, **kwargs):
        """Refused: the insertion lens is drawn by the browser (LENS_FIGURE_MESSAGE names its raster export)."""
        raise NotImplementedError(self.LENS_FIGURE_MESSAGE)

    # ---- part 2 (V7b): the panel's state, Find, Inspect's card, carriers of any variant, Genotype ----

    # The panel's places (features/variants/variantsState.ts VARIANTS_TABS, INSPECT_VIEWS, FIND_KINDS, LEGACY_TAB_MAP).
    VARIANTS_TABS = ("find", "inspect", "genotype", "compare")
    VARIANTS_INSPECT_VIEWS = ("reads", "graph", "sequence", "evidence", "reads+graph")
    VARIANTS_FIND_KINDS = ("all", "snps", "indels", "svs", "insertions", "differences", "bubbles")
    VARIANTS_LEGACY_TABS = {"snps": ("find", "snps", None), "svs": ("find", "svs", None), "combos": ("genotype", None, None),
                            "lens": ("inspect", None, "reads"), "identify": ("inspect", None, "sequence"),
                            "insertions": ("find", "insertions", None)}
    # The shared evidence policy's defaults (services/variant_policy.py EvidencePolicy, variantIdentity.ts).
    VARIANT_POLICY_DEFAULTS = {"includePutative": True, "includeConflicting": False, "includeAmbiguous": False,
                               "includeDuplicates": False, "includeQcFail": False}
    # Find's request defaults (services/variant_find.py MAX_COUNTS_DEFAULT) and the merge's kinds.
    FIND_MAX_COUNTS = 40
    # Inspect's card (features/variants/inspect/inspectModel.ts INSPECT_DEFAULTS).
    INSPECT_DEFAULTS = {"find_pad": 500, "max_carrier_requests": 6, "native_window": 2000, "fuzzy_margin_bp": 10,
                        "het_share": (0.2, 0.8), "zygosity_min_reads": 8}
    # Genotype's options (genotypeModel.ts DEFAULT_GENOTYPE_OPTIONS; services/variant_genotype.py) and the split
    # dialog's limits (variantSplit.ts SPLIT_DEFAULT_TOP / SPLIT_SOFT_LIMIT / SPLIT_HARD_LIMIT).
    GENOTYPE_DEFAULTS = {"source": "selected", "require_all": True, "min_fraction": 0.02, "label_h1h2": True}
    GENOTYPE_SOURCES = ("selected", "informative", "hp", "haplotype")
    GENOTYPE_MIN_READS = 3
    SPLIT_DEFAULT_TOP = 4
    SPLIT_SOFT_LIMIT = 8
    SPLIT_HARD_LIMIT = 16
    # The SV rule's floor (services/sv_events.py SV_EVIDENCE_FLOOR; a drift test keeps them one): a saved Find SV spec
    # below it is refused, as the hub refuses it.
    SV_EVIDENCE_FLOOR_BP = 10
    GENOTYPE_HIT_MESSAGE = (
        "A lifted difference or a graph variant is grouped by its per-read states, which need its hub hit (with its "
        "stateSpec): pass the ref as get_feature_selection()['refs'] gives it (its 'hub_hit'), or a query_hits() row.")

    def _variants_post(self, path: str, body: dict, genome: Optional[str] = None, reads: Optional[dict] = None) -> dict:
        """POST with the call's read snapshot (_variants_reads: the browser's read filters under the client's read
        policy, as its signalFilterUrl sends them) on the URL, and the panel genome."""
        return self._post_json_or_raise(self._variants_url(path, reads if reads is not None else self._variants_reads(), genome),
                                        body)

    @classmethod
    def _variant_policy(cls, policy) -> dict:
        """A full EvidencePolicy (camelCase) from a dict in either spelling; unknown fields are refused."""
        snake = {"include_putative": "includePutative", "include_conflicting": "includeConflicting",
                 "include_ambiguous": "includeAmbiguous", "include_duplicates": "includeDuplicates",
                 "include_qcfail": "includeQcFail"}
        out = dict(cls.VARIANT_POLICY_DEFAULTS)
        for k, v in dict(policy or {}).items():
            name = k if k in out else snake.get(k)
            if name is None:
                raise ValueError(f"unknown policy field {k!r} (fields: {', '.join(cls.VARIANT_POLICY_DEFAULTS)})")
            if not isinstance(v, bool):
                raise ValueError(f"policy.{name} must be True or False")
            out[name] = v
        return out

    def _browser_variants_state(self) -> dict:
        state = self._settings_snapshot().get("variants_state")
        return dict(state) if isinstance(state, dict) else {}

    def _panel_policy(self, policy) -> dict:
        """The policy given, else the open Variants panel's (get_variants_state), else the defaults."""
        if policy is None:
            policy = self._browser_variants_state().get("policy")
        return self._variant_policy(policy)

    # The read-policy fields a SNP parameter dict can carry (services/variants_endpoint.py scan_params): the call's read
    # snapshot sets them, never a reused scan's ``params`` (audit 63 Codex m2 #4).
    SNP_READ_FIELDS = ("include_duplicates", "include_qcfail", "hide_uncalled", "min_footprints", "min_fp_quality", "spanning")

    def _snp_read_params(self, params: Optional[dict], reads: dict, toggles: bool = True) -> dict:
        """SNP calling parameters with their read fields from the call's read snapshot: duplicates and QC-fail in the
        body (as the browser's Find sends them), uncalled reads / Min footprints / quality / spanning left to the
        request URL's query (the one place the server reads them when the body does not). ``toggles`` False: no
        duplicate / QC-fail fields either (Genotype takes them from its policy, variant_genotype._alleles_body)."""
        out = {k: v for k, v in dict(params or {}).items() if k not in self.SNP_READ_FIELDS}
        if toggles:
            out["include_duplicates"] = bool(reads.get("include_duplicates"))
            out["include_qcfail"] = bool(reads.get("include_qcfail"))
        return out

    def _browser_read_scope(self, dataset: Optional[str], chrom: Optional[str] = None, single: bool = False) -> Optional[list]:
        """The dataset's selected panel's read subset in the open browser (variants_state.read_scope: Keep only, a
        split panel; [] an empty one), else None: every read (Codex audit 63 m2 #6)."""
        st = self._browser_variants_state()
        scope = st.get("genotype_read_scope") if single and isinstance(st.get("genotype_read_scope"), dict) else st.get("read_scope")
        entry = scope.get(str(dataset)) if isinstance(scope, dict) and dataset is not None else None
        if not isinstance(entry, dict) or not isinstance(entry.get("read_ids"), list):
            return None
        # (on any chromosome: a Keep only is a read set; a panel on another one shows none of ``chrom``'s reads
        # outside it, Codex audit 63 G7 #5)
        return [str(x) for x in entry["read_ids"]]

    def _browser_pool(self, dataset: Optional[str], which: str) -> tuple:
        """(genome, dataset ids) of the open browser's pool on ``dataset``'s reference (its panel's own genome, else
        the main one): ``which`` "find" (Find's and Inspect's) or "genotype" (Genotype's selected-variants pool), as
        variants_state publishes them (Codex audit 63 D-14). (None, None) without a browser."""
        st = self._browser_variants_state()
        pools, genomes = st.get("pools"), st.get("dataset_genomes")
        if not isinstance(pools, dict):
            return None, None
        genome = (genomes or {}).get(str(dataset)) if dataset is not None and isinstance(genomes, dict) else None
        entry = pools.get(genome or "")
        ids = entry.get(which) if isinstance(entry, dict) else None
        return genome or None, ([str(x) for x in ids] if isinstance(ids, list) else None)

    def _browser_pool_view(self, genome: Optional[str]) -> Optional[tuple]:
        """(chrom, start, end) Genotype reads a pool on ``genome`` in (its first member's panel view, genotypeReadScope),
        as variants_state publishes it; None without one."""
        pools = self._browser_variants_state().get("pools")
        entry = pools.get(genome or "") if isinstance(pools, dict) else None
        v = entry.get("view") if isinstance(entry, dict) else None
        if isinstance(v, dict) and all(k in v for k in ("chrom", "start", "end")):
            return str(v["chrom"]), int(v["start"]), int(v["end"])
        return None

    def _browser_snp_params(self) -> dict:
        """The open panel's SNP filters (variants_state.params), else none."""
        browser = self._browser_variants_state()
        return dict(browser.get("params")) if isinstance(browser.get("params"), dict) else {}

    def _effective_policy(self, policy, reads: Optional[dict] = None) -> dict:
        """genotypeModel.ts effectivePolicy (= variantsState.ts effectiveEvidencePolicy, Find's): the policy's tiers,
        duplicates / QC-fail from the read track's Show duplicates / QC-fail alone (here: the call's read snapshot,
        _variants_reads)."""
        out = self._panel_policy(policy)
        if reads is None:
            reads = self._variants_reads()
        out["includeDuplicates"] = bool(reads.get("include_duplicates"))
        out["includeQcFail"] = bool(reads.get("include_qcfail"))
        return out

    def _browser_evidence_policy(self, policy, reads: Optional[dict] = None) -> dict:
        """The policy the browser's Find, Inspect, carriers and Compare send (variantsState.ts effectiveEvidencePolicy):
        the policy given, else the open panel's, with duplicates and QC-fail reads as the read track shows them (here
        the client's read policy, set_read_policy), unless the given policy names them itself (Codex r2 HIGH 7)."""
        out = self._panel_policy(policy)
        if reads is None:
            reads = self._variants_reads(policy=policy)
        # (a policy naming them is a layer of the call's snapshot, _variants_reads: the scan, the SNP parameters and
        # this policy read the same reads, audit 63 Codex m2 #2)
        out["includeDuplicates"] = bool(reads.get("include_duplicates", False))
        out["includeQcFail"] = bool(reads.get("include_qcfail", False))
        return out

    def _browser_conflict_options(self, conflict_options) -> Optional[dict]:
        """The SV clip-conflict options given, else the browser's (get_variants_state()['conflict_options'],
        the store's svConflictOptions every Variants request sends); None: the server's defaults."""
        if conflict_options is not None:
            return dict(conflict_options)
        browser = self._browser_variants_state().get("conflict_options")
        return dict(browser) if isinstance(browser, dict) else None

    def set_variants_tab(self, tab: str, view: Optional[str] = None, *, find_kind: Optional[str] = None,
                         focus=None, policy: Optional[dict] = None) -> dict:
        """Show a place of the open browser's Variants panel (opening it docked, as every Variants action does):
        ``tab`` "find", "inspect", "genotype" or "compare" (3.2.0's "snps", "svs", "combos", "lens", "identify" and
        "insertions" are mapped as a session's are), ``view`` Inspect's view ("reads", "graph", "sequence",
        "evidence", "reads+graph"), ``find_kind`` Find's kind chip ("all", "snps", "indels", "svs", "insertions",
        "differences", "bubbles"), ``focus`` the one variant Inspect shows (a variant ref: an ``sv`` / ``var-snp`` /
        ``var-diff`` / ``graph-bubble`` FeatureRef, a hub hit or a simple SV dict) and ``policy`` the shared evidence
        policy (``{"includePutative": True, ...}``; snake_case too; fields left out keep their defaults). Kept with
        the session; get_variants_state() reads it back."""
        tab = str(tab or "").strip().lower()
        kind, v = find_kind, view
        if tab in self.VARIANTS_LEGACY_TABS:
            tab, k0, v0 = self.VARIANTS_LEGACY_TABS[tab]
            kind, v = kind or k0, v or v0
        if tab not in self.VARIANTS_TABS:
            raise ValueError("tab is one of " + ", ".join(self.VARIANTS_TABS))
        if v is not None and v not in self.VARIANTS_INSPECT_VIEWS:
            raise ValueError("view is one of " + ", ".join(self.VARIANTS_INSPECT_VIEWS))
        if v is not None and tab != "inspect":
            raise ValueError("view is Inspect's: pass tab='inspect'")
        if kind is not None and kind not in self.VARIANTS_FIND_KINDS:
            raise ValueError("find_kind is one of " + ", ".join(self.VARIANTS_FIND_KINDS))
        op: Dict[str, Any] = {"op": "place", "tab": tab}
        if v is not None:
            op["view"] = v
        if kind is not None:
            op["find_kind"] = kind
        if focus is not None:
            op["focus"] = self._variant_focus_ref(focus)
        if policy is not None:
            op["policy"] = self._variant_policy(policy)
        return self._post("/api/jupyter/settings", {"variants": op})

    @staticmethod
    def _sv_ref_end(v: dict) -> Optional[int]:
        """An SV ref's replaced span end, whatever its classification (svFeatures.ts svClusterOfFeature; Codex audit 63
        D-13): its shape's end (else ref + ref_len), a deletion's own end; None for a plain insertion."""
        row = v.get("row") or {}
        t = v.get("t") or "I"
        shape = row.get("svShape") or row.get("sv_shape")
        if isinstance(shape, dict) and all(isinstance(shape.get(k), (int, float)) for k in ("ref_len", "alt_len")):
            e = shape.get("end")
            return int(e) if isinstance(e, (int, float)) and math.isfinite(e) else int(v["ref"]) + int(shape["ref_len"])
        end = row.get("end")
        if t == "D" and isinstance(end, (int, float)) and int(end) > int(v["ref"]) + 1:
            return int(end)
        return None

    def _variant_focus_ref(self, ref) -> dict:
        """A ref as the panel's focus (a FeatureRef in camelCase, as variants.focus holds it)."""
        item = self._variant_selection_item(ref, None)
        if item.get("kind") in self.VARIANT_REF_KINDS:
            out = {"kind": item["kind"], "source": item["source"], "id": item["id"]}
            for snake, camel in (("dataset_id", "datasetId"), ("chrom", "chrom"), ("start", "start"), ("end", "end"),
                                 ("label", "label"), ("variant_key", "variantKey"), ("variantKey", "variantKey"),
                                 ("hub_hit", "hubHit"), ("datasetId", "datasetId"), ("hubHit", "hubHit"),
                                 ("sv_shape", "svShape"), ("svShape", "svShape"),   # a replacement's span (svFeatures.ts)
                                 ("aliases", "aliases")):   # the variant's records (Codex r3: resolved by them first)
                if item.get(snake) is not None:
                    out[camel] = item[snake]
            return out
        # A hub hit: its kind from the set (hub/kinds.ts), the hit as its ref.
        type_kind = {"var.sv": "sv", "var.diff": "var-diff", "var.snp": "var-snp", "graph.bubble": "graph-bubble"}
        set_id = str(item.get("set_id") or "")
        kind = type_kind.get(item.get("type_id") or "") or (
            "var-diff" if set_id.startswith("browser:diff:") else "var-snp" if set_id.startswith("browser:snp:")
            else "graph-bubble" if set_id.startswith("browser:graph:") else "sv")
        out = {"kind": kind, "source": set_id, "id": str(item.get("hit_id"))}
        if set_id.startswith("browser:diff:"):
            out["datasetId"] = set_id[len("browser:diff:"):]
        for k in ("chrom", "start", "end", "label"):
            if item.get(k) is not None:
                out[k] = item[k]
        return out

    def get_variants_state(self) -> dict:
        """The open browser's Variants panel, as it reports it: ``open`` (the panel is open), ``tab``, ``find_kind``,
        ``view`` (Inspect's), ``focus`` (the one focused variant, or None), ``policy`` (the shared evidence policy),
        ``genotype`` (Genotype's options: source, require_all, min_fraction, label_h1h2), ``params`` (the SNP scan's
        filters), ``passing_only``, ``conflict_options`` (the SV row's conflict rules) and ``classic`` (the
        ``?variants_classic=1`` layout). With no browser synced yet: the defaults, ``open`` False."""
        state = self._browser_variants_state()
        g = dict(self.GENOTYPE_DEFAULTS)
        out = {"open": False, "tab": "find", "find_kind": "all", "view": "reads", "focus": None,
               "policy": dict(self.VARIANT_POLICY_DEFAULTS), "genotype": g, "params": dict(self.VARIANT_SNP_DEFAULTS),
               "passing_only": True, "conflict_options": None, "classic": False}
        out.update(state)
        return out

    def find_variants(self, region=None, *, kinds="all", datasets: Optional[Sequence[str]] = None,
                      filters: Optional[dict] = None, policy: Optional[dict] = None, scan: Optional[bool] = None,
                      max_counts: Optional[int] = None, match: Optional[dict] = None, as_dataframe: bool = True,
                      conflict_options: Optional[dict] = None, read_filters: Optional[dict] = None,
                      graph_bases_max: Optional[int] = None):
        """Variants › Find: the view's variants merged by variantKey across SV rows, SNP scans, live-lift differences
        and graph insertions, one row per variant with a cell per dataset (``POST /api/variants/find``, the merge the
        panel renders).

        Args:
            region: ``"chr3:1,000-2,000"``, ``(chrom, start, end)``, or None for the browser's view.
            kinds: "all" or any of "snps", "indels", "svs", "insertions", "differences", "bubbles" (Find's chips).
            datasets: The pooled datasets (default: the open browser's Find pool on the main reference, as the
                panel pools; without a browser every loaded dataset, in the server's order).
            filters: The SNP scan's filters (``min_maf``, ``min_depth``, ``both_strands``, ``min_bq``, ``min_mapq``,
                ``mode``; default the panel's, VARIANT_SNP_DEFAULTS), ``passing_only`` (True: calls failing a filter
                are left out, as Find's Show failing off) and ``min_len`` (the SV row's minimum length; default the
                server's).
            policy: The shared evidence policy (default: the open panel's, else putative in, conflicting and
                ambiguous out). Duplicates and QC-fail reads follow the client's read policy (set_read_policy), as the
                browser's follow its read toggles, unless ``policy`` names them.
            scan: Scan SNPs first in each aligned dataset of the pool (the merge reads cached scans only, as the panel's
                Auto scan does before it asks). Default: when the kinds include SNPs or indels.
            max_counts: Carrier counts computed for rows without a cell of their own (server default 40).
            graph_bases_max: How many unresolved small graph insertions one request reads the bases of, every package and
                target together (server default 200); the rest are read by a later request.
            match: The identity layer's match options (services/variant_identity.py), as the server takes them.
            conflict_options: The SV clip-conflict options (default: the browser's SV conflict settings,
                get_variants_state()['conflict_options'], as Find sends them; none set: the server's).
            read_filters: The read filters (as scan_snps; default the open browser's under set_read_policy). One
                snapshot is taken for the call: the SNP scans it runs and the merge use the same reads, so a cell
                never says ``not_scanned`` because the two disagreed.

        Returns a DataFrame, one row per variant: ``variantKey``, ``kind``, ``chrom``, ``start``, ``end``, ``length``,
        ``matched``, ``seen_as``, ``find_kinds``, ``aliases``, ``cells`` (per dataset, per source: counts, or the
        status saying why there are none, e.g. ``not_scanned``, ``lifted_not_scanned``, ``no_feature``), and for
        each dataset the cell the table shows, chosen as the panel chooses it (a SNP row reads its SNP call first;
        a lifted dataset its differences): ``<dataset>.source`` (sv, snp, diff or graph), ``<dataset>.stat``
        ("carriers", or "minor_allele" for a SNP call), ``<dataset>.carriers`` (carrier reads; None for a SNP call),
        ``<dataset>.minor`` (a SNP call's minor-allele reads), ``<dataset>.n`` (reads), ``<dataset>.share`` (carrier
        share or minor-allele fraction) and ``<dataset>.status`` ("counted" or the status).
        ``df.attrs["find"]`` holds the rest of the reply (region, policy, datasets with each source's status, graph,
        kind_counts). ``as_dataframe=False`` returns the server's dict. Plot it with pandas; the table is the
        browser's."""
        # The browser's Find scope (the tab's dataset's panel, on its own reference) when neither the view nor the
        # pool is named (FindTab scope; Codex audit 63 G4 #6): never the main view for a pool on another reference.
        # Named datasets are read on their own reference and, without a region, in their pool's view (Find's scope when
        # it is that reference's; G5 #13): never the main view and reference for a pool on another assembly.
        explicit_region = region is not None
        find_genome = None
        named = [str(x) for x in datasets] if datasets is not None else None
        if named:
            find_genome = self._browser_pool(named[0], "find")[0]
            # (one pooled request reads one reference: named datasets the browser shows on different ones are refused,
            # never read in the first one's coordinates; G7 #9)
            refs = {self._browser_pool(d, "find")[0] for d in named}
            if len(refs) > 1:
                raise ValueError("datasets: these are shown on different references ("
                                 + ", ".join(sorted(r or "main" for r in refs)) + "); find_variants() reads one at a time")
        fs = self._browser_variants_state().get("find_scope") if region is None else None
        # (named datasets that are not Find's scope dataset: the first one's own panel view when the browser publishes
        # it, never another panel's view on the same reference; G6 #11)
        dv = self._browser_variants_state().get("dataset_views") if region is None and named else None
        own = dv.get(named[0]) if isinstance(dv, dict) else None
        # (also with no Find scope at all, e.g. a lifted-only workspace: G7 #9)
        if named and (not isinstance(fs, dict) or fs.get("dataset") not in named) and isinstance(own, dict) and own.get("chrom") \
                and own.get("end") is not None:
            region = (str(own["chrom"]), int(own["start"]), int(own["end"]))
            fs = None
        if isinstance(fs, dict) and fs.get("chrom") and fs.get("end") is not None \
                and (named is None or (fs.get("genome") or None) == find_genome):
            find_genome = fs.get("genome") or None
            region = (str(fs["chrom"]), int(fs["start"]), int(fs["end"]))
        elif region is None and find_genome:
            region = self._browser_pool_view(find_genome)
        chrom, start, end = self._variants_region(region)
        ks = [kinds] if isinstance(kinds, str) else list(kinds or ["all"])
        bad = [k for k in ks if k not in self.VARIANTS_FIND_KINDS]
        if bad:
            raise ValueError("kinds: any of " + ", ".join(self.VARIANTS_FIND_KINDS) + f" (got {', '.join(map(str, bad))})")
        f = dict(filters or {})
        allowed = list(self.VARIANT_SNP_DEFAULTS) + list(self.VARIANT_SNP_OPTIONAL)
        unknown = sorted(set(f) - set(allowed) - {"passing_only", "min_len"})
        if unknown:
            raise ValueError("Unknown filter(s): " + ", ".join(unknown) + " (filters: "
                             + ", ".join(allowed + ["passing_only", "min_len"]) + ")")
        browser = self._browser_variants_state()
        params = {**self.VARIANT_SNP_DEFAULTS, **(browser.get("params") if isinstance(browser.get("params"), dict) else {}),
                  **{k: v for k, v in f.items() if k in allowed and v is not None}}
        passing_only = bool(f.get("passing_only", browser.get("passing_only", True)))
        reads = self._variants_reads(read_filters, policy=policy)
        dup, qc = reads["include_duplicates"], reads["include_qcfail"]
        ids = list(datasets) if datasets is not None else None
        if ids is None:
            # The browser's Find pool (G3 #14: the panel never pools another reference's datasets); [] stays [].
            pools = self._browser_variants_state().get("pools")
            entry = pools.get(find_genome or "") if isinstance(pools, dict) else None
            ids = [str(x) for x in entry["find"]] if isinstance(entry, dict) and isinstance(entry.get("find"), list) else None
        # With Spanning reads only, a dataset is judged on the view its panel shows; Find reads one region, so a dataset
        # the browser shows on another view is left out (its counts, scans and statistics alike) and said, as FindTab
        # (merge audit 63 Codex 321 r3 #11, r4 #1 #2 #6). An explicit region is every dataset's view.
        other_view: List[str] = []
        if reads.get("spanning") and not explicit_region:
            dv = self._browser_variants_state().get("dataset_views")
            keep = (fs or {}).get("dataset") if isinstance(fs, dict) else None
            if isinstance(dv, dict) and dv:
                for ds in (ids if ids is not None else list(dv)):
                    v = dv.get(str(ds))
                    if str(ds) == keep or not isinstance(v, dict) or v.get("end") is None:
                        continue
                    if not (v.get("chrom") and self._canonical_chrom(v["chrom"]) == self._canonical_chrom(chrom)
                            and int(math.floor(v["start"])) == int(math.floor(start)) and int(math.ceil(v["end"])) == int(math.ceil(end))):
                        other_view.append(str(ds))
                if other_view:
                    ids = [str(d) for d in (ids if ids is not None else list(dv)) if str(d) not in other_view]
        if scan is None:
            scan = "all" in ks or "snps" in ks or "indels" in ks
        # Each pooled dataset's displayed reads on this chromosome (FindTab readIds; Codex audit 63 G4 #5): its scan and
        # its rows read that subset.
        scopes = {}
        for ds in (ids or []):
            sc = self._browser_read_scope(ds, chrom)
            if sc is not None:
                scopes[ds] = sorted(str(x) for x in sc)
        # ... and each one's reads hidden with Hide read (G5 #1): never counted, listed or scanned.
        hidden = self._browser_hidden_reads(ids if ids is not None else [d.get("id") for d in self.get_datasets()
                                                                         if isinstance(d, dict) and d.get("id")])
        # ... and each one's DAF strand where its panel shows one (3.1.4 merge Codex #5).
        strands = self._browser_strands(ids if ids is not None else [d.get("id") for d in self.get_datasets()
                                                                     if isinstance(d, dict) and d.get("id")])
        if scan:
            loaded = {d.get("id"): d for d in self.get_datasets() if isinstance(d, dict)}
            for ds in (ids if ids is not None else list(loaded)):
                dtype = (loaded.get(ds) or {}).get("data_type")
                if dtype not in (None, "bam"):
                    continue                       # a lifted dataset refuses SNP scans (its cells say so)
                try:
                    self.scan_snps(ds, (chrom, start, end), passing_only=False, as_dataframe=False, _reads=reads, _pooled=True,
                                   **({"read_ids": scopes[ds]} if ds in scopes else {}),
                                   **({"hidden_read_ids": hidden[ds]} if hidden.get(ds) else {}),
                                   **({"strand": strands[ds]} if strands.get(ds) else {}),
                                   **{k: params[k] for k in self.VARIANT_SNP_DEFAULTS},
                                   **{k: params[k] for k in self.VARIANT_SNP_OPTIONAL if params.get(k) is not None})
                except Exception:  # noqa: BLE001 - too wide, not a BAM: the cell's status says why
                    pass
        body: Dict[str, Any] = {"chrom": chrom, "start": int(math.floor(start)), "end": int(math.ceil(end)),
                                "policy": self._browser_evidence_policy(policy, reads),
                                "snp_params": self._snp_read_params(params, reads),
                                "snp_failing": not passing_only}
        if ids is not None:
            body["datasets"] = ids
        if scopes:
            body["read_ids"] = scopes
        if hidden:
            body["hidden_reads"] = hidden
        if strands:
            body["strands"] = strands
        if "all" not in ks:
            body["kinds"] = ks
        if f.get("min_len") is not None:
            body["min_len"] = int(f["min_len"])
        if max_counts is not None:
            body["max_counts"] = int(max_counts)
        if graph_bases_max is not None:
            body["graph_bases_max"] = int(graph_bases_max)
        if match is not None:
            body["match"] = dict(match)
        conflicts = self._browser_conflict_options(conflict_options)
        if conflicts is not None:
            body["conflict_options"] = conflicts
        reply = self._variants_post("/api/variants/find", body, genome=find_genome, reads=reads)
        if other_view and isinstance(reply, dict):
            reply["other_view"] = other_view
            reply.setdefault("notes", []).append(", ".join(other_view) + ": shown on another view; with Spanning reads only, "
                                                 "Find reads the datasets shown on this view (pass region= or go to one view)")
        if not as_dataframe:
            return reply
        return self._find_frame(reply)

    @staticmethod
    def _find_cell_order(row: dict, pool_kind: Optional[str]) -> list:
        """findModel.ts cellOrder: the sources a dataset's cell is read from, in order (the first with counts is shown,
        else the first status). A SNP row (an SNV / MNV, or seen as a SNP and not as an SV) reads its SNP call first;
        a lifted dataset reads its differences before an aligned dataset's SVs (audit 63 D-21; shared golden
        tests/fixtures/variants/variant_identity_golden.json "cell_order")."""
        seen = row.get("seen_as") or []
        snp_row = row.get("kind") in ("snv", "mnv") or ("snp" in seen and "sv" not in seen)
        if snp_row:
            return ["snp", "diff", "graph"] if pool_kind == "lifted" else ["snp", "sv", "graph"]
        return ["diff", "graph", "sv"] if pool_kind == "lifted" else ["sv", "graph", "diff"]

    @classmethod
    def _find_cell(cls, cell: dict, row: Optional[dict] = None, pool_kind: Optional[str] = None) -> dict:
        """One dataset's cell as Find's table shows it (findModel.ts cellView): the source it is read from, the
        statistic (``minor_allele`` for a SNP call: its minor-allele reads and fraction; ``carriers`` otherwise:
        carrier reads and share), the reads, and else the status saying why there are no counts."""
        order = cls._find_cell_order(row or {}, pool_kind)
        out = {"source": None, "stat": None, "carriers": None, "minor": None, "n": None, "share": None, "status": None}
        for src in order:
            c = cell.get(src)
            if isinstance(c, dict) and isinstance(c.get("carriers"), (int, float)) and not isinstance(c.get("carriers"), bool):
                n = c.get("n")
                if src == "snp":
                    share = c["maf"] if isinstance(c.get("maf"), (int, float)) else (c["carriers"] / n if n else None)
                    out.update(source=src, stat="minor_allele", minor=c["carriers"], n=n, share=share, status="counted")
                else:
                    out.update(source=src, stat="carriers", carriers=c["carriers"], n=n,
                               share=(c["carriers"] / n if n else None), status="counted")
                return out
        for src in order:
            c = cell.get(src)
            if isinstance(c, dict) and c.get("status"):
                out["status"] = c["status"]
                return out
        a = cell.get("all")
        if isinstance(a, dict) and a.get("status"):
            out["status"] = a["status"]
        return out

    FIND_CELL_FIELDS = ("source", "stat", "carriers", "minor", "n", "share", "status")

    def _find_frame(self, reply: dict):
        pd = _ensure_pandas()
        pool = [(d["dataset_id"], d.get("kind")) for d in reply.get("datasets") or []]
        base = ["variantKey", "kind", "chrom", "start", "end", "length", "matched", "seen_as", "find_kinds", "aliases", "cells"]
        rows = []
        for r in reply.get("rows") or []:
            row = {k: r.get(k) for k in base if k != "find_kinds"}
            row["find_kinds"] = r.get("findKinds")
            for ds, kind in pool:
                cell = self._find_cell((r.get("cells") or {}).get(ds) or {}, r, kind)
                for x in self.FIND_CELL_FIELDS:
                    row[f"{ds}.{x}"] = cell[x]
            rows.append(row)
        cols = base + [f"{ds}.{x}" for ds, _k in pool for x in self.FIND_CELL_FIELDS]
        df = pd.DataFrame(rows, columns=cols)
        df.attrs["find"] = {k: v for k, v in reply.items() if k != "rows"}
        return df

    # -- Inspect's card

    def _variant_ref_loose(self, ref, dataset: Optional[str] = None) -> dict:
        """_variant_ref, also taking a lift difference as the browser's one selection holds it (``var-diff`` with
        its dataset, chrom, start and end but no allele size): what its carriers and its card need."""
        try:
            return self._variant_ref(ref, dataset)
        except ValueError:
            r = ref.to_dict() if hasattr(ref, "to_dict") and not isinstance(ref, dict) else ref
            if not isinstance(r, dict):
                raise
            r = {("dataset_id" if k == "datasetId" else "set_id" if k == "setId" else "hit_id" if k == "hitId" else k): v
                 for k, v in r.items()}
            src = str(r.get("source") or r.get("set_id") or "")
            if not (r.get("kind") == "var-diff" or src.startswith("browser:diff:")) or r.get("start") is None or not r.get("chrom"):
                raise
            ds = r.get("dataset") or r.get("dataset_id") or dataset or (src[len("browser:diff:"):] if src.startswith("browser:diff:") else None)
            start = int(r["start"])
            end = int(r.get("end") if r.get("end") is not None else start)
            return {"kind": "var-diff", "dataset": ds, "chrom": r["chrom"], "t": None, "ref": None, "len": None, "pos": start,
                    "id": r.get("id") or r.get("hit_id"), "target": {"ref_start": start, "ref_end": end}, "row": r}

    def _focus_info(self, v: dict) -> dict:
        """inspectModel.ts describeFocus: kind, start, end, length of a ref."""
        r = v["row"]
        if v["kind"] in ("sv", "var-diff") and v["t"] in ("I", "D") and v["len"] is not None:
            kind = "ins" if v["t"] == "I" else "del"
            start = int(v["ref"])
            end = start if kind == "ins" else int((v["target"] or {}).get("ref_end") or start + int(v["len"]))
            return {"kind": kind, "start": start, "end": end, "length": int(v["len"])}
        start = int(r.get("start") if r.get("start") is not None else v["pos"] or 0)
        end = int(r.get("end") if r.get("end") is not None else start)
        if v["kind"] == "var-snp":
            # The call its id names (an insertion, a deletion or a substitution of its length), not always a one-base
            # SNV (Codex audit 63 D-17; inspectModel.ts describeFocus).
            rid = str(r.get("hit_id") or r.get("id") or "")
            p = self._parse_snp_id(rid.split(":", 3)[3] if rid.startswith("snp:") and rid.count(":") >= 3 else rid)
            if p is not None:
                if p["kind"] == "ins":
                    return {"kind": "ins", "start": p["pos"] + 1, "end": p["pos"] + 1, "length": p["length"]}
                # (variant_identity.from_snp's span: a deletion's length, else one base)
                return {"kind": "del" if p["kind"] == "del" else "snv", "start": p["pos"],
                        "end": p["pos"] + (p["length"] if p["kind"] == "del" else 1), "length": p["length"]}
            return {"kind": "snv", "start": start, "end": max(end, start + 1), "length": 1}
        kind = "ins" if start == end else "rep"
        key = str(r.get("variantKey") or r.get("variant_key") or "")
        parts = key.split("|")
        length = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else None
        return {"kind": kind, "start": start, "end": end if kind != "ins" else start, "length": length}

    @staticmethod
    def _canonical_chrom(name) -> str:
        """services/variant_identity.py canonical_chrom (``3``/``chr3`` -> ``chr3``, ``MT`` -> ``chrM``)."""
        s = str(name or "")
        core = s[3:] if s.lower().startswith("chr") else s
        if core.upper() in ("M", "MT"):
            return "chrM"
        if core.isdigit() or core.upper() in ("X", "Y"):
            return "chr" + core.upper()
        return s

    @staticmethod
    def _parse_snp_id(sid) -> Optional[dict]:
        """services/variant_identity.py parse_snp_id, the one SNP id decoder (shared golden ``snp_ids``), or None:
        ``pos`` (an insertion's anchor), ``kind``, ``alleles``, ``alt`` (an indel's event allele whichever side of the
        id it is on; None for a SNV), ``length``, ``inserted`` and ``boundary``."""
        import re
        text = str(sid if sid is not None else "")
        parts = text.split(":")
        if len(parts) not in (3, 4) or not re.match(r"^[0-9]{1,12}$", parts[0]) or parts[1] not in ("snv", "ins", "del"):
            return None
        pos, kind = int(parts[0]), parts[1]
        if pos >= 2 ** 32:                     # (variant_identity.MAX_SNP_POS)
            return None
        pair = parts[2].split("/")
        if len(pair) != 2 or not all(pair):
            return None
        a1, a2 = pair
        alt, length = None, 1
        if kind == "snv":
            label = re.compile(r"^(?:[ACGTN]+|REF|ALT\d*)$")
            if not (label.match(a1) and label.match(a2)) or a1 == a2:
                return None
            if set(a1 + a2) <= set("ACGTN"):
                if len(a1) != len(a2):
                    return None
                length = len(a1)
        else:
            labels = [a for a in (a1, a2) if a != "ref"]
            sign = "+" if kind == "ins" else "-"
            if len(labels) != 1 or not re.match(r"^[+-][1-9]\d*$", labels[0]) or labels[0][0] != sign:
                return None
            alt, length = labels[0], int(labels[0][1:])
            if length > 100_000:               # (variant_identity.MAX_SNP_INDEL)
                return None
        inserted = None
        if len(parts) == 4:
            inserted = parts[3].strip().upper()
            if kind != "ins" or not inserted or not set(inserted) <= set("ACGTYR") or len(inserted) != length:
                return None
        return {"id": text, "pos": pos, "kind": kind, "alleles": [a1, a2], "alt": alt, "length": length,
                "inserted": inserted, "boundary": pos + 1 if kind == "ins" else pos}

    def _resolve_find_row(self, rows: list, v: dict, info: dict) -> tuple:
        """inspectModel.ts resolveFindRow (variantRefIdentity.ts: one order, Codex r3): the ref's own records (its
        ``aliases``, or an SV of its dataset by id or t/ref/len, a difference or SNP by id; a 3.2.0 SNP id without an
        insertion's bases names the call that has them), else the ref's variantKey, else an older key that fits exactly
        one row (same chromosome, kind, position and length, no contradicting bases, alleles or dataset), else the
        closest row by |Δposition| + |Δlength| when unambiguous (never a small insertion of unknown bases: under
        ``unknown_insertion="separate"`` it is its own variant)."""
        r = v["row"]
        ds = v["dataset"]
        # Only rows on the ref's chromosome (Codex audit 63 D-6: an alias is a local id, the same on another chromosome
        # is another variant).
        chrom = r.get("chrom") or info.get("chrom")
        if chrom:
            want = self._canonical_chrom(chrom)
            rows = [row for row in rows if not row.get("chrom") or self._canonical_chrom(row["chrom"]) == want]

        def dsof(a):
            return a.get("dataset") or a.get("datasetId")

        def snp_names(saved, sid):
            saved, sid = str(saved), str(sid)
            if saved == sid:
                return True
            p = sid.split(":")
            return len(saved.split(":")) == 3 and len(p) == 4 and ":".join(p[:3]) == saved

        sv_ref = v["kind"] == "sv" and v["t"] in ("I", "D") and v["len"] is not None
        src = {"var-diff": "diff", "var-snp": "snp"}.get(v["kind"])
        rid = str(r.get("hit_id") or r.get("id") or "")
        snp_id = rid.split(":", 3)[3] if src == "snp" and rid.startswith("snp:") and rid.count(":") >= 3 else rid
        own = [a for a in (r.get("aliases") or []) if isinstance(a, dict) and a.get("id")]

        def named(row):          # the record the ref names (its kind, dataset and id)
            for a in row.get("aliases") or []:
                if sv_ref and a.get("source") == "sv" and dsof(a) == ds and a.get("t") == v["t"] and (
                        a.get("id") == f"{v['t']}:{v['ref']}:{v['len']}"
                        or (int(a.get("ref", -1)) == v["ref"] and int(a.get("len", -1)) == v["len"])):
                    return True
                if src and a.get("source") == src and (
                        snp_names(snp_id, a.get("id")) if src == "snp" else str(a.get("id")) in (rid, snp_id)) and (
                        not ds or not dsof(a) or dsof(a) == ds) and not (src == "diff" and not ds and "|" in rid):
                    return True
            return False

        def saved(row):          # the rest of its row's records when the ref was made
            return any(o.get("source") == a.get("source") and (o.get("dataset") or None) == (dsof(a) or None) and (
                o.get("hap") is None or a.get("hap") is None or str(o["hap"]) == str(a["hap"])) and (
                snp_names(o["id"], a.get("id")) if o.get("source") == "snp" else str(o["id"]) == str(a.get("id")))
                for a in row.get("aliases") or [] for o in own)
        for test in (named, saved):
            for row in rows:
                if test(row):
                    return row, []
        key = r.get("variantKey") or r.get("variant_key")
        # A ref naming a SNP call takes only a row of that call's geometry (variantRefIdentity.ts snpRowFits): a key
        # saved before the insertion convention moved can be a neighbour's key now (audit 63 Codex m1 #3).
        named_snp = self._parse_snp_id(snp_id) if src == "snp" else next(
            (self._parse_snp_id(o["id"]) for o in own if o.get("source") == "snp"), None)

        def fits(row):
            p = named_snp
            if not p:
                return True
            if row.get("kind") not in (("snv", "mnv") if p["kind"] == "snv" else (p["kind"],)):
                return False
            if int(row.get("start", -1)) != (p["boundary"] if p["kind"] == "ins" else p["pos"]):
                return False
            if p["kind"] != "snv" and row.get("length") is not None and int(row["length"]) != p["length"]:
                return False
            m = re.search(r"\|\+([ACGTYR]+)(?:\||$)", str(row.get("variantKey") or ""))
            return not (p["inserted"] and m and m.group(1) != p["inserted"])
        if key:
            hit = next((row for row in rows if row.get("variantKey") == key and fits(row)), None)
            if hit is not None:
                return hit, []
            legacy = [row for row in self._legacy_key_rows(
                rows, str(key), ds or next((o.get("dataset") for o in own if o.get("dataset")), None), v["kind"]) if fits(row)]
            if len(legacy) == 1:
                return legacy[0], []
        if info["kind"] == "ins" and info["length"] is not None and info["length"] < 50 and not sv_ref:
            return None, []      # a small insertion is exact (its anchor, length and bases): never the nearest one
        if named_snp:
            return None, []      # a SNP call is exact too: never a neighbouring call (audit 63 Codex m1 #3)
        scores = []
        for row in rows:
            same = {"ins": ("ins",), "del": ("del",), "snv": ("snv", "mnv")}.get(info["kind"], (row.get("kind"),))
            if row.get("kind") not in same:
                continue
            dpos = abs(int(row["start"]) - info["start"])
            dlen = abs(int(row.get("length") or 0) - info["length"]) if info["length"] is not None else 0
            n = max(int(row.get("length") or 0), info["length"] or 0)
            if dpos <= 50 and dlen <= max(50, 0.05 * n):
                scores.append((dpos + dlen, int(row["start"]), row))
        scores.sort(key=lambda x: (x[0], x[1]))
        if not scores:
            return None, []
        margin = self.INSPECT_DEFAULTS["fuzzy_margin_bp"]
        if len(scores) == 1 or scores[1][0] - scores[0][0] > margin:
            return scores[0][2], []
        return None, [s[2] for s in scores if s[0] - scores[0][0] <= margin]

    @staticmethod
    def _key_parts(key: str) -> Optional[dict]:
        parts = str(key).split("|")
        if len(parts) < 4:
            return None
        out = {"base": "|".join(parts[:4]), "seq": None, "scope": None, "alleles": None, "alt": None}
        for p in parts[4:]:
            if p.startswith("+"):
                out["seq"] = p[1:]
            elif p.startswith("@"):
                out["scope"] = p[1:].split("#")[0]
            elif p.startswith(">"):
                out["alt"] = p[1:]
            elif "/" in p:
                out["alleles"] = p
        return out

    def _legacy_key_rows(self, rows: list, key: str, dataset: Optional[str], kind: Optional[str]) -> list:
        """variantRefIdentity.ts legacyKeyRows: rows an older key (and the ref's dataset) may be."""
        k = self._key_parts(key)
        if not k:
            return []
        out = []
        for row in rows:
            p = self._key_parts(row.get("variantKey") or "")
            if not p or p["base"] != k["base"]:
                continue
            if k["seq"] and k["seq"] != p["seq"]:
                continue
            if k["alleles"] and p["alleles"] and k["alleles"] != p["alleles"]:
                continue
            # (a substitution known only by its ALT, m1 #12: never another ALT, nor a pair without it)
            if k["alt"] and ((p["alt"] and p["alt"] != k["alt"]) or (p["alleles"] and k["alt"] not in p["alleles"].split("/"))):
                continue
            if p["alt"] and k["alleles"] and p["alt"] not in k["alleles"].split("/"):
                continue
            aliases = row.get("aliases") or []
            datasets = {a.get("dataset") or a.get("datasetId") for a in aliases} - {None}
            if k["scope"]:
                scope_ds, _, hap = k["scope"].partition(":")
                if scope_ds not in datasets and not any(a.get("source") == scope_ds for a in aliases):
                    continue
                if hap and not any((a.get("dataset") or a.get("datasetId")) == scope_ds and str(a.get("hap") or "") == hap
                                   for a in aliases):
                    continue
            if dataset and kind != "graph-bubble" and dataset not in datasets:
                continue
            out.append(row)
        return out

    def _carrier_requests(self, row: Optional[dict], v: dict, info: dict, graph: bool) -> list:
        """inspectModel.ts carrierRequests: one request per alias of the row (or the ref alone), at most 6."""
        out, seen = [], set()
        limit = self.INSPECT_DEFAULTS["max_carrier_requests"]
        try:
            view = self.get_region() or {}
        except Exception:  # noqa: BLE001 - no browser: the SV's window
            view = {}

        def push(req):
            k = (req["source"], req["dataset_id"] if req["dataset_id"] else json.dumps(req["body"].get("feature"), sort_keys=True))
            if k in seen:
                # a richer alias (its replaced span known) replaces a geometry-free request (inspectModel.ts)
                for i, x in enumerate(out):
                    if (x["source"], x["dataset_id"] if x["dataset_id"] else json.dumps(x["body"].get("feature"), sort_keys=True)) == k \
                            and req["body"].get("ref_end") is not None and x["body"].get("ref_end") is None:
                        out[i] = req
                return
            if len(out) >= limit:
                return
            seen.add(k)
            out.append(req)
        chrom = (row or {}).get("chrom") or v["chrom"]

        def native(ds, t, ref, length, ref_end=None):
            # (a replaced span's end, for an insertion-classified replacement too: Codex audit 63 D-13)
            end = ref_end if ref_end is not None else (ref if t == "I" else ref + length)
            w = self.INSPECT_DEFAULTS["native_window"]
            if str(view.get("chrom")) == str(v["chrom"] or chrom) and int(view.get("start", 1e18)) <= ref and int(view.get("end", -1)) >= end:
                lo, hi = int(math.floor(view["start"])), int(math.ceil(view["end"]))
            else:
                lo, hi = max(0, ref - w), end + w
            body = {"source": "native", "dataset_id": ds, "chrom": v["chrom"] or chrom, "start": lo, "end": hi,
                    "t": t, "ref": ref, "len": length}
            if ref_end is not None:
                body["ref_end"] = ref_end
            push({"label": ds, "dataset_id": ds, "source": "native", "body": body})
        if v["kind"] == "sv" and v["dataset"] and v["t"] in ("I", "D") and v["len"] is not None:
            native(v["dataset"], v["t"], int(v["ref"]), int(v["len"]), self._sv_ref_end(v))
        for a in (row or {}).get("aliases") or []:
            ds = a.get("dataset") or a.get("datasetId")
            if a.get("source") == "sv" and ds and a.get("t") in ("I", "D"):
                ref_end = a.get("end") if isinstance(a.get("ref_len"), (int, float)) and isinstance(a.get("end"), (int, float)) else None
                native(ds, a["t"], int(a["ref"]), int(a["len"]), int(ref_end) if ref_end is not None else None)
            elif a.get("source") == "diff" and ds:
                body = {"source": "lifted", "dataset_id": ds, "chrom": chrom, "pos": int(row["start"]),
                        "end": max(int(row["start"]), int(row["end"]))}
                if a.get("id"):
                    body["item_id"] = a["id"]
                push({"label": ds, "dataset_id": ds, "source": "lifted", "body": body})
            elif a.get("source") == "graph" and graph and a.get("registration_id") and a.get("id"):
                push({"label": "graph", "dataset_id": None, "source": "graph",
                      "body": {"source": "graph", "registration_id": a["registration_id"], "revisions": a.get("revisions"),
                               "feature": a["id"]}})
        return out

    def _lift_boundary(self, req: dict) -> None:
        """A lift difference's own boundary by its id (useInspectData: the row's position is its representative's)."""
        b = req["body"]
        if not b.get("item_id"):
            return
        pad = self.INSPECT_DEFAULTS["find_pad"]
        try:
            ds = next((d for d in self.get_datasets() if d.get("id") == req["dataset_id"]), {}) or {}
            key = ((ds.get("live_lift") or {}).get("key")) or ""
            res = self._get("/api/lift/differences", {"dataset_id": req["dataset_id"], "lift_key": key, "chrom": b["chrom"],
                                                      "start": max(0, int(b["pos"]) - pad), "end": int(b["end"]) + pad,
                                                      "min_bp": 0}) or {}
            item = next((d for d in res.get("items") or []
                         if d.get("id") == b["item_id"] or str(b["item_id"]) in (d.get("aliases") or [])), None)
            if item:
                b["pos"], b["end"] = int(item["t_start"]), int(item["t_end"])
        except Exception:  # noqa: BLE001 - the row's position stands, as in the browser
            pass

    def _graph_alias_cohort(self) -> dict:
        """A graph alias's displayed reads (it has no one dataset): every dataset's panel subset and hidden reads as
        per-dataset maps, as Inspect's graph request sends them (Codex audit 63 G7 #7)."""
        scope = self._browser_variants_state().get("read_scope")
        ids = {str(k): sorted(map(str, v["read_ids"])) for k, v in (scope or {}).items()
               if isinstance(v, dict) and isinstance(v.get("read_ids"), list)} if isinstance(scope, dict) else {}
        try:
            every = [d.get("id") for d in self.get_datasets() if isinstance(d, dict) and d.get("id")]
        except Exception:  # noqa: BLE001 - no dataset list: the panels' subsets alone
            every = list(ids)
        hidden = {k: v for k, v in self._browser_hidden_reads(every).items() if v}
        return {**({"read_ids": ids} if ids else {}), **({"hidden_reads": hidden} if hidden else {})}

    def _dataset_span_view(self, dataset: str, chrom: str, genome: Optional[str] = None) -> Optional[list]:
        """The dataset's own panel view on ``chrom`` in the open browser (variants_state.dataset_views, as the browser's
        datasetPanelView), else its pool's or the main view (a browser that publishes no dataset view); None when no view
        is on ``chrom``. Spanning reads only is judged on it (merge audit 63 Codex 321 r3 #4-#6)."""
        try:
            views = (self._browser_variants_state() or {}).get("dataset_views")
        except Exception:  # noqa: BLE001 - no browser state: the fallbacks below
            views = None
        own = views.get(str(dataset)) if isinstance(views, dict) else None
        if isinstance(own, dict) and own.get("chrom") and own.get("end") is not None:
            if self._canonical_chrom(own["chrom"]) != self._canonical_chrom(chrom):
                return None
            return [int(math.floor(own["start"])), int(math.ceil(own["end"]))]
        try:
            pv = self._browser_pool_view(genome) if genome else None
            vc_, vs_, ve_ = pv if pv is not None else self._variants_region(None)
        except Exception:  # noqa: BLE001 - no browser view: no Spanning judgement
            return None
        if vc_ is None or self._canonical_chrom(vc_) != self._canonical_chrom(chrom):
            return None
        return [int(math.floor(vs_)), int(math.ceil(ve_))]

    def _displayed_view(self, dataset: str, chrom: str, info: dict) -> Optional[list]:
        """The dataset's panel view in the open browser when it shows the focus (useInspectData displayedView), else
        None: Spanning reads only is judged on it, never on a padded search window."""
        views = self._browser_variants_state().get("dataset_views")
        v = views.get(str(dataset)) if isinstance(views, dict) else None
        if not isinstance(v, dict) or not v.get("chrom") or self._canonical_chrom(v["chrom"]) != self._canonical_chrom(chrom):
            return None
        lo, hi = int(v["start"]), int(v["end"])
        return [lo, hi] if lo <= int(info["start"]) and hi >= max(int(info["start"]) + 1, int(info["end"])) else None

    def inspect_variant(self, ref, *, policy: Optional[dict] = None, graph: bool = True,
                        dataset: Optional[str] = None, conflict_options: Optional[dict] = None,
                        read_filters: Optional[dict] = None) -> dict:
        """Variants › Inspect's card for one variant: what it is, the pooled Find row it is (its "seen as" aliases),
        and each alias's carriers per dataset (``/api/variants/find`` around it with no counts, then one
        ``/api/variants/carriers`` request per alias, under the shared policy), as the card asks for them.

        Args:
            ref: A variant ref (see select_variants): an ``sv`` / ``var-diff`` / ``graph-bubble`` / ``var-snp``
                FeatureRef, a hub hit, a ``scan_snps()`` row, ``{"chrom", "pos", "len", "t", "dataset"}``.
            policy: The shared evidence policy (default: the open panel's, else the defaults; duplicates and
                QC-fail reads as the client's read policy shows them, as Find).
            graph: Count the graph alias's carriers too (the card's Graph view; a Preview view in the browser).
            conflict_options: The SV clip-conflict options (the browser's SV conflict settings), sent with the Find
                request and the native carrier requests as the card sends them; default: the browser's
                (get_variants_state()['conflict_options']), else the server's.

        Returns ``{focus: {kind, chrom, start, end, length}, row (the Find row, or None), ambiguous (rows that match
        about as well: none taken), find (the reply), carriers: [{label, dataset_id, source, request, response |
        error}], zygosity: {word, from} | None}``. A SNP's card shows its allele counts (``row``'s cells), no carrier
        requests, as in the browser. Graph and lifted sources are the host's: on a public server their requests are
        refused (``error``)."""
        v = self._variant_ref_loose(ref, dataset)
        if not v["chrom"]:
            raise ValueError("inspect_variant needs the variant's chrom")
        reads = self._variants_reads(read_filters, policy=policy)   # one snapshot for the Find and every carrier request
        pol = self._browser_evidence_policy(policy, reads)
        conflict_options = self._browser_conflict_options(conflict_options)
        info = self._focus_info(v)
        pad = self.INSPECT_DEFAULTS["find_pad"]
        out: Dict[str, Any] = {"focus": {"kind": info["kind"], "chrom": v["chrom"], "start": info["start"],
                                         "end": info["end"], "length": info["length"], "ref_kind": v["kind"],
                                         "dataset": v["dataset"]},
                               "row": None, "ambiguous": [], "find": None, "carriers": [], "zygosity": None}
        # Find's pool on the focus's reference, as useInspectData sends it (Codex audit 63 D-14)
        genome, pooled = self._browser_pool(v["dataset"], "find")
        # each dataset's displayed reads, hidden reads, and DAF strand, as useInspectData's inspectCohort
        scopes = {ds: sorted(map(str, sc)) for ds in (pooled or []) if (sc := self._browser_read_scope(ds, v["chrom"])) is not None}
        pool_strands = self._browser_strands(pooled or [])
        try:
            find = self._variants_post("/api/variants/find", {
                "chrom": v["chrom"], "start": max(0, info["start"] - pad), "end": max(info["start"], info["end"]) + pad + 1,
                "policy": pol, "max_counts": 0, **({"conflict_options": conflict_options} if conflict_options else {}),
                # the panel's SNP filters with the snapshot's reads: the scan Find cached is the one looked up (m2 #5)
                "snp_params": self._snp_read_params({**self.VARIANT_SNP_DEFAULTS, **self._browser_snp_params()}, reads),
                **({"datasets": pooled} if pooled is not None else {}), **({"read_ids": scopes} if scopes else {}),
                **({"hidden_reads": hid} if (hid := self._browser_hidden_reads(pooled or [])) else {}),
                **({"strands": pool_strands} if pool_strands else {}),
                # (the padded lookup is a search window: each dataset's displayed view showing the focus, G5 #14)
                **({"views": {ds: self._displayed_view(ds, v["chrom"], info) for ds in pooled}} if pooled else {})},
                genome=genome, reads=reads)
            out["find"] = find
            out["row"], out["ambiguous"] = self._resolve_find_row(find.get("rows") or [], v, info)
        except RuntimeError as exc:
            out["find_error"] = str(exc)
        if v["kind"] == "var-snp":
            return out
        reqs = self._carrier_requests(out["row"], v, info, graph)
        for req in reqs:
            if req["source"] == "lifted":
                self._lift_boundary(req)
        results = []
        for req in reqs:
            ds = req["dataset_id"]
            own = scopes.get(ds) if ds in scopes else self._browser_read_scope(ds, v["chrom"])
            hidden = self._browser_hidden_reads([ds]).get(ds) if ds else None
            ds_strand = (pool_strands.get(ds) if ds in pool_strands else self._browser_strands([ds]).get(ds)) if ds else None
            # (native and lifted alike: the lifted façade judges Spanning on the view too; Codex 321 r3 #5)
            shown = self._displayed_view(ds, v["chrom"], info) if req["source"] in ("native", "lifted") and ds else None
            body = {**req["body"], "policy": pol, "include_reads": req["source"] != "native",
                    **(self._graph_alias_cohort() if req["source"] == "graph" else {}),
                    **({"view": shown} if shown else {}),
                    **({"read_ids": sorted(map(str, own))} if own is not None else {}),
                    **({"hidden_read_ids": hidden} if hidden else {}),
                    **({"strand": ds_strand} if req["source"] == "native" and ds_strand else {}),
                    **({"conflict_options": conflict_options} if req["source"] == "native" and conflict_options else {})}
            entry = {"label": req["label"], "dataset_id": req["dataset_id"], "source": req["source"], "request": body}
            try:
                # (on the dataset's own reference, as useInspectData's carriers request, G3 #14)
                entry["response"] = self._variants_post("/api/variants/carriers", body,
                                                        self._browser_pool(req["dataset_id"], "find")[0], reads=reads)
            except RuntimeError as exc:
                entry["error"] = str(exc)
            results.append(entry)
        out["carriers"] = results
        out["zygosity"] = self._zygosity([e["response"] for e in results if "response" in e])
        return out

    def _zygosity(self, responses: list) -> Optional[dict]:
        """inspectModel.ts zygosityOf: the graph's word, else from the native carrier share."""
        g = next((r for r in responses if r.get("source") == "graph" and (r.get("variant") or {}).get("zygosity")
                  not in (None, "none")), None)
        if g:
            return {"word": g["variant"]["zygosity"], "from": "graph"}
        nat = next((r for r in responses if r.get("source") == "native"), None)
        if not nat:
            return None
        c = nat.get("counts") or {}
        n = int(c.get("carrier", 0)) + int(c.get("non_carrier", 0))
        if n < self.INSPECT_DEFAULTS["zygosity_min_reads"] or not c.get("carrier"):
            return None
        share = c["carrier"] / n
        lo, hi = self.INSPECT_DEFAULTS["het_share"]
        return {"word": "homozygous" if share > hi else "heterozygous" if share >= lo else "low carrier share", "from": "native"}

    # -- carriers of any variant (the façade)

    #: The graph section's carrier_status (graph insertions by id or {contig | target, position}), kept as it is.
    _graph_carrier_status = carrier_status

    @staticmethod
    def _graph_feature_input(feature) -> bool:
        """Whether carrier_status gets the graph section's input: an ``ins:`` id, graph_features() rows, or
        ``{contig | target, position}`` (no variant-ref fields)."""
        if isinstance(feature, str):
            return feature.startswith("ins:")
        if isinstance(feature, dict):
            if str(feature.get("id") or "").startswith("ins:") and not feature.get("kind"):
                return True
            return bool(feature.get("contig") or feature.get("target")) and feature.get("position") is not None \
                and not feature.get("kind") and not feature.get("dataset") and not feature.get("dataset_id")
        return False

    def _graph_bubble_body(self, v: dict) -> dict:
        """A graph-bubble ref's façade request: its set names the registration, revisions and target binding."""
        src = str(v["row"].get("source") or v["row"].get("set_id") or "")
        if not src.startswith("browser:graph:"):
            raise ValueError("A graph-bubble ref's source is its hub set 'browser:graph:<registration>:<revisions>:<binding>'")
        rest = src[len("browser:graph:"):]
        reg, _, tail = rest.partition(":")
        revisions, _, binding = tail.rpartition(":")
        start, end = v["row"].get("start"), v["row"].get("end")
        if start is None or end is None or int(start) != int(end):
            raise ValueError("Carriers vs non-carriers on graph bounds: insertions only in this release (this graph "
                             "bubble is not an insertion; its paths' states: get_feature_states())")
        return {"source": "graph", "registration_id": reg, "revisions": json.loads(revisions),
                "feature": {"target": binding, "position": int(start)}}

    def carrier_status(self, feature, datasets: Optional[Sequence[str]] = None, *, registration: Optional[str] = None,
                       as_dataframe: bool = False, policy: Optional[dict] = None, region=None,
                       conflict_options: Optional[dict] = None, read_filters: Optional[dict] = None, **options):
        """Every read's carrier status for one variant.

        A graph insertion (an id from graph_features(), its dict, or ``{"contig": "chr3", "position": <boundary>}``)
        is judged by the graph rule (``/api/graph/carriers``) exactly as in 3.2: statuses ``carrier``,
        ``non-carrier``, ``not covering``; ``options`` as there (``part``, ``flank``, ``junction``, ``spanning``,
        ``margin``, ``min_allele_fraction``, ``native_window``, ``native_non_carriers``). Returns ``{"feature",
        "observations", "reads": [{dataset, id, aid, path, hap, status, evidence}], "counts", "notes"}``.

        Any other variant ref (an ``sv`` FeatureRef or ``{"chrom", "pos", "len", "t", "dataset"}``, a lifted
        difference ``var-diff``, a ``graph-bubble`` insertion) goes through the carrier façade
        (``/api/variants/carriers``, as Inspect's card): each source keeps its rule (native SV evidence tiers,
        live-lift difference alleles, graph path carriage) and answers in one shape and vocabulary: ``carrier``
        (with ``tier``), ``non_carrier``, ``not_covering``, ``conflicting``, ``ambiguous``, ``other_allele``, under
        the shared ``policy`` (default: the open panel's; duplicates and QC-fail reads as the client's read policy
        shows them, as the browser's read toggles). ``region`` (native SVs): the reads' window (default: the
        browser's view when it holds the SV, else the SV ± 2 kb, as the card). ``conflict_options`` (native SVs):
        the SV clip-conflict options (default: the browser's, get_variants_state()['conflict_options']). Returns
        the façade's reply
        (``source``, ``rule``, ``variant``, ``counts``, ``tiers``, ``datasets``, ``reads``, ``notes``).

        ``as_dataframe=True`` returns the per-read rows as a DataFrame."""
        if feature is None or self._graph_feature_input(feature):
            return self._graph_carrier_status(feature, datasets, registration=registration, as_dataframe=as_dataframe,
                                              read_filters=read_filters, **options)
        if options:
            raise ValueError("Graph options (" + ", ".join(sorted(options)) + ") are for graph insertions by id; a "
                             "variant ref's carriers follow its source's rule")
        v = self._variant_ref_loose(feature)
        if v["kind"] == "var-snp":
            raise ValueError("A SNP has alleles, not carriers: its reads by allele are genotype_groups([snp]) (or "
                             "scan_snps() for its counts)")
        if v["kind"] == "graph-bubble":
            body = self._graph_bubble_body(v)
            if datasets is not None:
                body["datasets"] = list(datasets)
        elif v["kind"] == "var-diff":
            if not v["dataset"]:
                raise ValueError("A lifted difference's carriers need its dataset")
            t = v["target"]
            body = {"source": "lifted", "dataset_id": v["dataset"], "chrom": v["chrom"], "pos": int(t["ref_start"]),
                    "end": int(t["ref_end"])}
            info = {"start": int(t["ref_start"]), "end": int(t["ref_end"])}   # (its displayed view: r3 #5)
            if v["id"]:
                body["item_id"] = str(v["id"])
        else:
            if v["len"] is None:
                raise ValueError("An SV's carriers need its type and length: an sv ref id '<I|D>:<ref>:<len>', or "
                                 "{'chrom', 'pos', 'len', 't', 'dataset'}")
            if not v["dataset"]:
                raise ValueError("An SV's carriers are per dataset: pass its dataset")
            t, ref, length = v["t"] or "I", int(v["ref"]), int(v["len"])
            ref_end = self._sv_ref_end(dict(v, t=t))
            info = {"kind": "ins" if t == "I" else "del", "start": ref, "end": ref if t == "I" else (ref_end or ref + length),
                    "length": length}
            if region is not None:
                chrom, lo, hi = self._variants_region(region)
                body = {"source": "native", "dataset_id": v["dataset"], "chrom": chrom, "start": int(lo), "end": int(hi),
                        "t": t, "ref": ref, "len": length, **({"ref_end": ref_end} if ref_end is not None else {})}
            else:
                vv = dict(v, t=t)
                body = self._carrier_requests(None, vv, info, False)[0]["body"]
        reads = self._variants_reads(read_filters, policy=policy)
        body["policy"] = self._browser_evidence_policy(policy, reads)
        body["include_reads"] = True
        # The dataset's displayed reads, as Inspect's card asks (its panel subset on this chromosome, its hidden
        # reads; Codex audit 63 G5 #2).
        ds = body.get("dataset_id")
        if body.get("source") == "graph" and "read_ids" not in body and "hidden_reads" not in body:
            body.update(self._graph_alias_cohort())
        if ds:
            own = self._browser_read_scope(ds, body.get("chrom"))
            if own is not None and "read_ids" not in body:
                body["read_ids"] = sorted(map(str, own))
            hidden = self._browser_hidden_reads([ds]).get(ds)
            if hidden and "hidden_read_ids" not in body:
                body["hidden_read_ids"] = hidden
            # (the dataset's displayed view, where Spanning reads only is judged; never the padded window: G6 #13)
            if body.get("source") in ("native", "lifted") and "view" not in body:
                shown = self._displayed_view(ds, body.get("chrom") or v["chrom"], info)
                if shown is not None:
                    body["view"] = shown
            if body.get("source") == "native" and "strand" not in body:
                st = self._browser_strands([ds]).get(ds)
                if st:
                    body["strand"] = st
        if body.get("source") == "native":
            conflicts = self._browser_conflict_options(conflict_options)
            if conflicts is not None:
                body["conflict_options"] = conflicts
        reply = self._variants_post("/api/variants/carriers", body, reads=reads)
        if as_dataframe:
            return _ensure_pandas().DataFrame(reply.get("reads") or [],
                                              columns=["dataset_id", "id", "status", "tier", "raw", "hap", "read"])
        return reply

    # -- Genotype

    def _genotype_options(self, partial, min_fraction, label_h1h2, source) -> dict:
        """The options given, else the open panel's Genotype options, else GENOTYPE_DEFAULTS."""
        g = dict(self.GENOTYPE_DEFAULTS)
        b = self._browser_variants_state().get("genotype")
        if isinstance(b, dict):
            g.update({k: b[k] for k in g if b.get(k) is not None})
        if partial is not None:
            g["require_all"] = not bool(partial)
        if min_fraction is not None:
            g["min_fraction"] = float(min_fraction)
        if label_h1h2 is not None:
            g["label_h1h2"] = bool(label_h1h2)
        if source is not None:
            g["source"] = source
        if g["source"] not in self.GENOTYPE_SOURCES:
            raise ValueError("source is one of " + ", ".join(self.GENOTYPE_SOURCES))
        if not 0 <= float(g["min_fraction"]) <= 0.5:
            raise ValueError("min_fraction is 0-0.5")
        return g

    @staticmethod
    def _is_engine_ref(r) -> bool:
        """An already engine-form ref (genotypeModel.ts engineRef, as /api/variants/genotype takes it): a SNP with its
        ``snp`` object, an SV with ``sv`` and its dataset, a difference / graph state with its hub ``hit``."""
        if not isinstance(r, dict) or "set_id" in r or "setId" in r:
            return False
        k = r.get("kind")
        return ((k == "snp" and isinstance(r.get("snp"), dict) and bool(r["snp"].get("id")))
                or (k == "sv" and isinstance(r.get("sv"), dict) and bool(r.get("dataset_id")))
                or (k in ("difference", "graph") and isinstance(r.get("hit"), dict)))

    def _genotype_ref(self, ref) -> dict:
        """genotypeModel.ts engineRef: one ref as the engine takes it (an engine-form ref as it is: Codex audit 63
        G3 #12, both documented forms)."""
        if hasattr(ref, "to_dict") and not isinstance(ref, dict):
            ref = ref.to_dict()
        r = dict(ref) if isinstance(ref, dict) else ref
        if self._is_engine_ref(r):
            return r
        found = self._find_hit_ref(r) if isinstance(r, dict) else None
        if found is not None:
            return found
        hit = r.get("hub_hit") or r.get("hubHit") if isinstance(r, dict) else None
        states_kind = {"var-diff": "difference", "graph-bubble": "graph"}.get(r.get("kind") if isinstance(r, dict) else None) \
            or {"var.diff": "difference", "graph.bubble": "graph"}.get((hit or {}).get("typeId") if isinstance(hit, dict) else None)
        if states_kind:
            # Read by its per-read states (the hub's resolver): the hit is the ref (genotypeModel.ts engineRef).
            if not isinstance(hit, dict) or not isinstance(hit.get("stateSpec"), dict):
                raise ValueError(self.GENOTYPE_HIT_MESSAGE)
            return {"kind": states_kind, "id": str(r.get("id") or r.get("hit_id") or hit.get("hitId")),
                    "label": r.get("label") or hit.get("label") or states_kind, "hit": hit}
        v = self._variant_ref(r)
        row = v["row"]
        if v["kind"] == "var-snp":
            rid = str(row.get("hit_id") or row.get("id") or "")
            sid = rid.split(":", 3)[3] if rid.startswith("snp:") and rid.count(":") >= 3 else rid
            p = self._parse_snp_id(sid)
            if p is None:
                raise ValueError(f"A SNP's id is '<pos>:<kind>:<allele>/<allele>' (an insertion's with its bases: "
                                 f"'<pos>:ins:ref/+1:T') as scan_snps() gives it (got {sid!r})")
            a1, a2 = p["alleles"]
            # One decoder (Codex audit 63 D-10): an indel's event allele, length and bases are the id's, whichever side
            # of it the event is on (an insertion-major id is '+1/ref'); a SNV's alt is the scan row's when it has one.
            snv_alt = row.get("alt") if row.get("alt") in (a1, a2) else a2
            snp = {"id": sid, "pos": p["pos"], "kind": p["kind"],
                   "alleles": list(row["alleles"]) if "scan_key" in row and row.get("alleles") is not None else [a1, a2],
                   "alt": snv_alt if p["kind"] == "snv" else p["alt"], "length": p["length"]}
            seq = p["inserted"] or (row.get("inserted") if p["kind"] == "ins" else None)
            if seq:
                snp["inserted"] = str(seq).upper()
            # (an insertion between its anchor and the next base, as Find names it: G5 #23)
            at = f"{int(snp['pos']) + 1:,}^{int(snp['pos']) + 2:,}" if p["kind"] == "ins" else f"{int(snp['pos']) + 1:,}"
            label = row.get("label") or f"{a1}>{a2} @ {at}"
            out = {"kind": "snp", "id": sid, "label": label, "snp": snp}
            if v.get("chrom"):
                out["chrom"] = str(v["chrom"])     # the engine refuses another chromosome's (Codex audit 63 m1 #4)
            ds = v["dataset"] or ((hit.get("datasets") or [None])[0] if isinstance(hit, dict) else None)
            if ds:
                out["dataset_id"] = ds
            return self._with_pooled_hit(out, row)
        if v["kind"] == "sv" and v["len"] is not None:
            t = v["t"] or "I"
            if not v["dataset"] and isinstance(hit, dict) and hit.get("datasets"):
                v["dataset"] = hit["datasets"][0]
            if not v["dataset"]:
                raise ValueError("An SV is grouped per dataset: pass its dataset")
            sv = {"t": t, "ref": int(v["ref"]), "len": int(v["len"])}
            ref_end = self._sv_ref_end(dict(v, t=t, row=row))
            if ref_end is not None:
                sv["end"] = ref_end
            n = sv["len"]                          # svFeatures.ts svShortName: "INS 2k", "DEL 350"
            size = (f"{n / 1000:.1f}".removesuffix(".0") + "k") if n >= 1000 else str(n)
            name = f"{'INS' if t == 'I' else 'DEL'} {size}"
            return self._with_pooled_hit({"kind": "sv", "id": f"{t}:{sv['ref']}:{sv['len']}", "label": row.get("label") or name,
                                          "dataset_id": v["dataset"], **({"chrom": str(v["chrom"])} if v.get("chrom") else {}),
                                          "sv": sv}, row)
        raise ValueError(self.GENOTYPE_HIT_MESSAGE)

    def _find_hit_ref(self, r: dict) -> Optional[dict]:
        """A raw Find hit (``browser:variants-find``, as get_feature_selection()['hits'] or a forwarded hub hit gives
        it) as the engine takes it (Codex audit 63 G3 #7): a lift difference or graph insertion by its hit; an SV or
        SNP row by its spec (t / length / ref_end, or a dataset's SNP call) with the hit for each dataset's own rule.
        None when ``r`` is not one."""
        hit = r.get("hit") if isinstance(r.get("hit"), dict) else r
        # (get_feature_selection()['hits'] spells them in snake case)
        hit = dict(hit)
        for snake, camel in (("set_id", "setId"), ("hit_id", "hitId"), ("type_id", "typeId"), ("state_spec", "stateSpec")):
            if snake in hit and camel not in hit:
                hit[camel] = hit.pop(snake)
        set_id = str(r.get("set_id") or r.get("setId") or hit.get("setId") or "")
        if set_id != "browser:variants-find":
            return None
        if not isinstance(hit.get("stateSpec"), dict):
            # A selection summary (no stateSpec): the selected ref holding this hit (Codex audit 63 G4 #9).
            try:
                sel_refs = (self.get_feature_selection() or {}).get("refs") or []
            except Exception:  # noqa: BLE001 - no browser
                sel_refs = []
            # (a ticked pooled Find row holds it as pooled_hit; a handed-off one as hub_hit)
            full = next((h for x in sel_refs if isinstance(x, dict)
                         for h in (x.get("hub_hit"), x.get("hubHit"), x.get("pooled_hit"), x.get("pooledHit"))
                         if isinstance(h, dict) and h.get("hitId") == hit.get("hitId") and isinstance(h.get("stateSpec"), dict)), None)
            if full is None:
                raise ValueError("This Find hit is a selection summary (no per-read rule): pass the Find row's ref "
                                 "(get_feature_selection()['refs'])")
            hit = dict(full)
        spec = hit["stateSpec"]
        if spec.get("kind") == "sv" and not isinstance(spec.get("byDataset"), dict) and int(spec.get("length") or 0) < self.SV_EVIDENCE_FLOOR_BP:
            raise ValueError(f"This saved Find row ({spec.get('length')} bp) is below the SV rule's {self.SV_EVIDENCE_FLOOR_BP} bp "
                             "floor: tick it again in Variants › Find to read each dataset by its own call")
        hit = dict(hit, setId=set_id)
        hit_id = str(hit.get("hitId") or r.get("hit_id") or "")
        label = str(hit.get("label") or r.get("label") or hit_id)
        chrom = {"chrom": str(hit["chrom"])} if hit.get("chrom") else {}
        type_id = hit.get("typeId")
        if type_id in ("var.diff", "graph.bubble") or spec.get("kind") in ("difference", "graph"):
            kind = "graph" if type_id == "graph.bubble" or spec.get("kind") == "graph" else "difference"
            return {"kind": kind, "id": hit_id, "label": label, "hit": hit, **chrom}
        if spec.get("kind") == "sv" and spec.get("t") in ("I", "D") and spec.get("length") and hit.get("start") is not None:
            sv = {"t": spec["t"], "ref": int(hit["start"]), "len": int(spec["length"]),
                  **({"end": int(spec["ref_end"])} if spec.get("ref_end") is not None else {})}
            return {"kind": "sv", "id": f"{sv['t']}:{sv['ref']}:{sv['len']}", "label": label,
                    "dataset_id": (hit.get("datasets") or [None])[0], "sv": sv, "hit": hit, **chrom}
        by = spec.get("byDataset") if isinstance(spec.get("byDataset"), dict) else {}
        sid = next((s.get("snpId") for s in by.values() if isinstance(s, dict) and s.get("kind") == "snp" and s.get("snpId")), None)
        if spec.get("kind") == "snp" and sid:
            return {"kind": "snp", "id": sid, "label": label, "snp": {"id": sid}, "hit": hit, **chrom}
        raise ValueError("This Find hit names no variant the engine can read (pass the Find row's ref: get_feature_selection()['refs'])")

    @staticmethod
    def _nested_find_hit(row: dict) -> Optional[dict]:
        """The Find hit a SNP or SV ref carries, whichever published field holds it (``pooled_hit`` / ``pooledHit`` of a
        ticked pooled row, ``hub_hit`` / ``hubHit`` of a handed-off or saved one), in the hub's camel case; None
        without one (genotypeModel.ts findHitOf; Codex audit 63 G5 #10)."""
        for key in ("pooled_hit", "pooledHit", "hub_hit", "hubHit"):
            h = row.get(key)
            if not isinstance(h, dict):
                continue
            h = dict(h)
            for snake, camel in (("set_id", "setId"), ("hit_id", "hitId"), ("type_id", "typeId"), ("state_spec", "stateSpec")):
                if snake in h and camel not in h:
                    h[camel] = h.pop(snake)
            if h.get("setId") == "browser:variants-find" and isinstance(h.get("stateSpec"), dict):
                return h
        return None

    def _with_pooled_hit(self, out: dict, row: dict) -> dict:
        """A pooled Find row's rules go with its SV or SNP ref, as engineRef sends them (Codex audit 63 G3 #3): the
        engine reads each dataset by its own (stateSpec.byDataset). A saved row's hit without them goes too, after the
        same below-floor refusal the engine makes (G5 #10): it is never dropped for the ref's generic rule."""
        hit = self._nested_find_hit(row)
        if hit is not None:
            spec = hit["stateSpec"]
            if spec.get("kind") == "sv" and not isinstance(spec.get("byDataset"), dict) \
                    and int(spec.get("length") or 0) < self.SV_EVIDENCE_FLOOR_BP:
                raise ValueError(f"This saved Find row ({spec.get('length')} bp) is below the SV rule's "
                                 f"{self.SV_EVIDENCE_FLOOR_BP} bp floor: tick it again in Variants › Find to read each "
                                 "dataset by its own call")
            out["hit"] = hit
        return out

    def _genotype_title(self, refs: list) -> str:
        """genotypeModel.ts inputsTitle."""
        if len(refs) > 4:
            return f"{len(refs)} variants"
        return " + ".join(str(r.get("label") or r.get("id") or (r.get("snp") or {}).get("id") or r.get("kind")) for r in refs) or "genotype"

    def _browser_strands(self, datasets) -> dict:
        """{dataset: "CT" | "GA"} for the datasets whose selected panel in the open browser shows one DAF strand
        (variants_state.strands, scanTarget.ts strandsByDataset); {} without a browser."""
        try:
            st = self._browser_variants_state() or {}
        except Exception:  # noqa: BLE001 - no browser: both strands
            st = {}
        strands = st.get("strands") if isinstance(st.get("strands"), dict) else {}
        want = set(datasets)
        return {ds: v for ds, v in strands.items() if ds in want and v in ("CT", "GA")}

    def _browser_hidden_reads(self, datasets) -> dict:
        """{dataset: [read ids]} hidden with Hide read in the open browser's panels of ``datasets``
        (selectionParity hiddenReadsByDataset); {} without a browser."""
        try:
            sel = self.get_feature_selection()
        except Exception:  # noqa: BLE001 - no browser: nothing is hidden
            sel = {}
        hidden = (sel or {}).get("hidden_reads") if isinstance((sel or {}).get("hidden_reads"), dict) else {}
        want = set(datasets)
        return {ds: sorted(map(str, v)) for ds, v in hidden.items() if ds in want and v}

    def _genotype_request(self, refs, source, partial, min_fraction, label_h1h2, policy, datasets, region, params,
                          read_ids, genome, reads: Optional[dict] = None) -> tuple:
        opts = self._genotype_options(partial, min_fraction, label_h1h2, source)
        if refs is None and opts["source"] == "selected":
            self._selection_settled()
            sel = self.get_feature_selection()
            refs = [r for r in sel.get("refs") or [] if r.get("kind") in self.VARIANT_REF_KINDS]
            # SNPs ticked only in the SNP channel: Genotype's inputs too (variants_state.snp_ticks, G4 #11)
            # (one SNP id on one chromosome is one input, whichever datasets selected it: the tab's genotypeInputs; G7 #14)
            held = set()
            kept = []
            for r in refs:
                parts = str(r.get("id") or "").split(":", 3)
                if r.get("kind") == "var-snp" and len(parts) == 4:
                    k = (parts[3], self._canonical_chrom(str(r.get("chrom") or parts[2])))
                    if k in held:
                        continue
                    held.add(k)
                kept.append(r)
            refs = kept
            fs = self._browser_variants_state().get("find_scope") or {}
            for t in self._browser_variants_state().get("snp_ticks") or []:
                if not isinstance(t, dict) or not t.get("id"):
                    continue
                for chrom in (t.get("chroms") or [None]):
                    on = chrom or fs.get("chrom") or ""
                    if (str(t["id"]), self._canonical_chrom(str(on))) in held:
                        continue
                    # (one input per id and chromosome, as the tab's genotypeInputs: an id without bases ticked in two
                    # datasets is one column, read by anchor and length in each; G6 #10)
                    for ds in (t.get("datasets") or [fs.get("dataset") or ""])[:1]:
                        refs.append({"kind": "var-snp", "source": "snp-channel", "id": f"snp:{ds}:{on}:{t['id']}",
                                     "chrom": on or None, **({"dataset_id": ds} if ds else {})})
            if not refs:
                raise ValueError("Select variants first (select_variants), or pass refs=[...]")
        if hasattr(refs, "to_dict") and hasattr(refs, "columns"):
            refs = refs.to_dict("records")
        if isinstance(refs, dict):
            refs = [refs]
        engine = [dict(self._genotype_ref(r), **({"_channel_tick": True} if isinstance(r, dict) and r.get("source") == "snp-channel" else {}))
                  for r in (refs or [])]
        # (every input's own datasets first: a SNP given from two datasets pools both; Codex audit 63 G9 #4)
        own = list(dict.fromkeys([r["dataset_id"] for r in engine if r["kind"] in ("sv", "snp") and r.get("dataset_id")]
                                 + [d for r in engine for d in ((r.get("hit") or {}).get("datasets") or [])]))
        # (given refs too, e.g. a replayed selection or scan_snps() rows: one input per SNP id and chromosome, after
        # conversion to the engine form; G8 #11, G9 #12)
        seen, kept = set(), []
        for r in engine:
            if r.get("kind") == "snp":
                k = (str(r.get("id")), self._canonical_chrom(str(r.get("chrom") or "")))
                if k in seen:
                    continue
                seen.add(k)
            kept.append(r)
        engine = kept
        if datasets is None:
            # The open browser's Genotype pool on the refs' reference, as the tab pools selected variants (Codex audit
            # 63 D-14); without a browser the refs' own datasets, else every loaded one.
            pool_genome, pooled = self._browser_pool(own[0] if own else None, "genotype") if opts["source"] == "selected" else (None, None)
            # (an explicit empty pool stays empty; the pool's reference and its view are Genotype's, G3 #14)
            datasets = pooled if pooled is not None else own or [d.get("id") for d in self.get_datasets() if isinstance(d, dict) and d.get("id")]
            if genome is None and pool_genome:
                genome = pool_genome
                view = self._browser_pool_view(pool_genome)
                if region is None and view is not None:
                    region = view
        chrom, start, end = self._variants_region(region)
        # Channel-only ticks on the asked chromosome only, as the tab reads ticksOn(state, chrom) (G4 #11): a tick of
        # another chromosome is skipped, never sent to be refused.
        engine = [r for r in engine if not (isinstance(r, dict) and r.get("_channel_tick")
                                            and r.get("chrom") and self._canonical_chrom(r["chrom"]) != self._canonical_chrom(chrom))]
        for r in engine:
            if isinstance(r, dict):
                r.pop("_channel_tick", None)
        browser = self._browser_variants_state()
        p = dict(params) if params is not None else {**self.VARIANT_SNP_DEFAULTS, **(browser.get("params") or {})}
        if reads is not None:
            p = self._snp_read_params(p, reads, toggles=False)
        body: Dict[str, Any] = {"chrom": chrom, "start": int(math.floor(start)), "end": int(math.ceil(end)),
                                "datasets": list(datasets), "refs": engine if opts["source"] == "selected" else [],
                                "source": opts["source"], "partial": not opts["require_all"],
                                "min_fraction": float(opts["min_fraction"]), "auto_phase": bool(opts["label_h1h2"]),
                                "policy": self._effective_policy(policy, reads), "params": p,
                                "conflict_options": browser.get("conflict_options")}
        if read_ids is None:
            # each dataset's selected panel's read subset on this chromosome, as Genotype's readScope sends it (m2 #6)
            # (one dataset: the cohort Genotype groups when it is alone, genotype_read_scope, G3 #15)
            single = len(body["datasets"]) == 1
            scoped = {ds: ids for ds in body["datasets"] if (ids := self._browser_read_scope(ds, chrom, single)) is not None}
            read_ids = scoped or None
        if read_ids is not None:
            body["read_ids"] = {k: [str(x) for x in v] for k, v in dict(read_ids).items()}
        # the reads hidden with Hide read: never grouped (genotypeModel genotypeBody hidden_reads, Codex audit 63 G4 #3)
        hidden = self._browser_hidden_reads(body["datasets"])
        if hidden:
            body["hidden_reads"] = hidden
        strands = self._browser_strands(body["datasets"])   # (genotypeBody strands; 3.1.4 merge Codex #5)
        if strands:
            body["strands"] = strands
        if genome:
            body["_panel_genome"] = genome
        return body, self._genotype_title(engine) if engine else opts["source"]

    def genotype_groups(self, refs=None, *, source: Optional[str] = None, partial: Optional[bool] = None,
                        min_fraction: Optional[float] = None, policy: Optional[dict] = None,
                        datasets: Optional[Sequence[str]] = None, region=None, label_h1h2: Optional[bool] = None,
                        params: Optional[dict] = None, read_ids: Optional[dict] = None, genome: Optional[str] = None,
                        as_dataframe: bool = True, read_filters: Optional[dict] = None):
        """Variants › Genotype: the reads of each pooled dataset grouped by their genotype at the selected variants
        (``POST /api/variants/genotype``, the one engine every Group / Split button runs; SNPs and native SVs
        through ``/api/variants/alleles``, the rest through the hub's per-read states, so Hub › Combinations counts
        the same).

        Args:
            refs: Variant refs (default: the browser's one selection, as Genotype's chips): SNPs (scan_snps() rows,
                ``var-snp`` refs), SVs (``sv`` refs, ``{"chrom", "pos", "len", "t", "dataset"}``), and lifted
                differences / graph variants with their hub hit (``get_feature_selection()["refs"]``). At most 8, of
                which at most 4 SVs, differences and graph variants.
            source: "selected" (the refs), "informative" (informative SNPs), "hp" (HP tag), "haplotype" (a lifted
                dataset's haplotypes). Default: the panel's, else "selected".
            partial: Group reads that see only some of the variants ("?" where a read has no call); default False
                (Require calls at all selected). ``min_fraction`` (0.02): groups under this share merge into Other.
            label_h1h2: Label two complementary SNP combinations holding most reads H1 / H2 (default True).
            policy: The shared evidence policy (default: the panel's); duplicate / QC-fail reads also follow the
                client's read policy, as the browser's follow the read track's toggles.
            datasets: The pooled datasets (default: the open browser's Genotype pool on the refs' reference, as
                the tab pools them; without a browser the refs' own, else every loaded dataset). ``region``: the view
                (default: the browser's). ``params``: the SNP scan filters (default: the panel's). ``read_ids``:
                ``{dataset: [read names]}`` to group only those reads (default: each dataset's selected panel's
                subset in the open browser on this chromosome, as the panel's Genotype reads it; else every read).
                ``read_filters``: the read filters (as scan_snps; default the open browser's under set_read_policy).

        Returns a DataFrame of the genotype groups (``key``: the group's identity across datasets, its column ids and
        alleles in the one column order, SNPs by position then the other refs; ``label``, ``kind`` combo / other / not-informative,
        ``alleles``, then per dataset its reads and share: ``<dataset>``, ``<dataset>.share``); ``df.attrs["genotype"]``
        holds the engine's reply (per dataset: engine, groups, read assignments, notes saying why a dataset could not
        be grouped). ``as_dataframe=False`` returns the reply. The table is the browser's (no figure)."""
        reads = self._variants_reads(read_filters, policy=policy)
        body, title = self._genotype_request(refs, source, partial, min_fraction, label_h1h2, policy, datasets, region,
                                             params, read_ids, genome, reads)
        # (on the pool's own reference when the browser's Genotype pool is on one, G3 #14)
        genome = body.pop("_panel_genome", None) or genome
        reply = self._variants_post("/api/variants/genotype", body, genome, reads=reads)
        reply = {**reply, "title": title}
        if not as_dataframe:
            return reply
        pd = _ensure_pandas()
        ds_ids = [d["dataset_id"] for d in reply.get("datasets") or []]
        rows = []
        for r in reply.get("table") or []:
            row = {"key": r["key"], "label": r["label"], "kind": r["kind"], "alleles": r.get("alleles")}
            for ds in ds_ids:
                row[ds] = (r.get("counts") or {}).get(ds, 0)
                row[f"{ds}.share"] = (r.get("shares") or {}).get(ds)
            rows.append(row)
        df = pd.DataFrame(rows, columns=["key", "label", "kind", "alleles"] + [c for ds in ds_ids for c in (ds, f"{ds}.share")])
        df.attrs["genotype"] = reply
        return df

    # How long group_by_genotype / split_by_genotype wait for the tab to say what it did (seconds).
    GENOTYPE_OP_WAIT = 15.0
    GENOTYPE_OP_NO_TAB = (
        "{what} is done by the browser tab (it groups or opens read panels, a view of the browser), and no browser tab "
        "is connected to this server (a headless server has none). The genotype groups and their reads are here: "
        "genotype_groups() (as_dataframe=False: each dataset's read assignments), and quantify_variant(..., "
        "comparison='genotype-datasets') compares them.")
    GENOTYPE_OP_QUEUED = (
        "Queued: no browser tab has applied it yet (none answered within {wait:g} s). It is applied when a tab polls; "
        "get_variants_state()['ops'] then says what the tab did.")

    def _genotype_op(self, action: str, reply: dict, title: str, group_keys: Optional[list] = None,
                     wait: Optional[float] = None) -> tuple:
        """Queue a Group / Split for the browser tab and wait for its acknowledgement (audit 63 D-24): ``(op_id, ack)``,
        the tab's ``{op_id, ok, message, panel_ids, ...}`` or None when no tab answered within ``wait`` seconds (look
        it up later with genotype_op_status(op_id)). With no tab connected at all (no Variants state synced: a
        headless server) it is refused before anything is queued."""
        import time
        import uuid
        if not self._browser_variants_state():
            raise RuntimeError(self.GENOTYPE_OP_NO_TAB.format(what="Group in this panel" if action == "group"
                                                             else "Split into panels"))
        op_id = uuid.uuid4().hex
        op: Dict[str, Any] = {"op": "genotype", "action": action, "title": title, "result": reply, "op_id": op_id}
        if group_keys is not None:
            op["group_keys"] = list(group_keys)
        self._post("/api/jupyter/settings", {"variants": op})
        deadline = time.monotonic() + float(self.GENOTYPE_OP_WAIT if wait is None else wait)
        while True:
            ack = self._find_op_ack(op_id)
            if ack is not None:
                return op_id, ack
            if time.monotonic() >= deadline:
                return op_id, None
            time.sleep(0.25)

    def _find_op_ack(self, op_id: str) -> Optional[dict]:
        for ack in self._browser_variants_state().get("ops") or []:
            if isinstance(ack, dict) and ack.get("op_id") == op_id:
                return ack
        return None

    def genotype_op_status(self, op_id: str) -> dict:
        """What the browser tab did with a group_by_genotype / split_by_genotype operation (by the ``op_id`` they
        return): ``status`` "applied" (with the tab's ``panel_ids`` and ``group_keys`` for a split), "refused" (with
        its ``message``) or "unknown" (no tab has acknowledged it: still pending, or the tab that took it is gone;
        the tab keeps its last 20 acknowledgements)."""
        ack = self._find_op_ack(str(op_id))
        if ack is None:
            return {"op_id": str(op_id), "status": "unknown"}
        return {**ack, "status": "applied" if ack.get("ok") else "refused"}

    def _genotype_op_result(self, reply: dict, ack: Optional[dict], wait: Optional[float], op_id: Optional[str] = None) -> dict:
        if ack is None:
            return {**reply, "status": "queued", "op_id": op_id, "op_message": self.GENOTYPE_OP_QUEUED.format(
                wait=float(self.GENOTYPE_OP_WAIT if wait is None else wait))}
        if not ack.get("ok"):
            raise RuntimeError(f"The browser refused it: {ack.get('message') or 'no reason given'}")
        return {**reply, "status": "applied", "op_id": op_id, "op_message": ack.get("message")}

    def _no_informative(self, reply: dict, hint: str = "") -> dict:
        """No read is informative here under the read filters: ordinary data, not an error (audit 63 Codex m2 #12, the
        D-note's neutral empty result). Nothing is sent to the tab."""
        why = next((n for d in reply.get("datasets") or [] for n in d.get("notes") or []), None)
        return {**reply, "status": "no_informative_reads", "op_id": None, "opened": [], "panels": 0, "panel_ids": [],
                "requested": [], "op_message": why or f"No read is informative at all of {reply['title']} here{hint}."}

    @staticmethod
    def _live_genotype(reply: dict) -> list:
        """The datasets whose reads were grouped (applyResult's `live`)."""
        return [d for d in reply.get("datasets") or []
                if d.get("engine") and any(g.get("kind") == "combo" and g.get("count", 0) > 0 for g in d.get("groups") or [])]

    def group_by_genotype(self, refs=None, *, wait: Optional[float] = None, **options) -> dict:
        """Group in this panel: each pooled dataset's read panel groups its reads by genotype at the variants (one
        named group per genotype, Other and Not informative), as Genotype's "Group in this panel" (and every old
        Group button) does. Options as genotype_groups(). The engine's reply is computed here and the browser
        applies exactly it. Returns the reply (``genotype_groups(..., as_dataframe=False)``) with ``status``:
        "applied" (the tab grouped the panels) or "queued" (no tab answered within ``wait`` seconds, default
        GENOTYPE_OP_WAIT); a tab's refusal raises RuntimeError with its reason, and with no browser tab connected
        (a headless server) it is refused: use genotype_groups()."""
        options.pop("as_dataframe", None)
        reply = self.genotype_groups(refs, as_dataframe=False, **options)
        if not self._live_genotype(reply):
            return self._no_informative(reply, " (pass partial=True to group reads that see some of them)")
        op_id, ack = self._genotype_op("group", reply, reply["title"], wait=wait)
        return self._genotype_op_result(reply, ack, wait, op_id)

    def split_by_genotype(self, refs=None, *, groups: Optional[Sequence[str]] = None, top: int = SPLIT_DEFAULT_TOP,
                          max_panels: int = SPLIT_SOFT_LIMIT, wait: Optional[float] = None, **options) -> dict:
        """Split into panels: one read panel per genotype group per pooled dataset, beside their source panels and
        moving with the view, as Genotype's "Split into panels…" opens them (the same split: an insertion's carriers
        keep their rule). Options as genotype_groups().

        Args:
            groups: The genotype groups to open, by key or label (the table's ``key`` / ``label``); default the
                ``top`` (4) groups by reads, as the dialog ticks them.
            max_panels: The dialog's soft limit (8): asking for more panels raises unless you raise it; never more
                than SPLIT_HARD_LIMIT (16) at a time.

        Returns the engine's reply with what the browser tab did (audit 63 D-24): ``status`` "applied" with
        ``opened`` (the group keys), ``panels`` (how many panels it opened) and ``panel_ids`` (theirs), or "queued"
        (no tab answered within ``wait`` seconds, default GENOTYPE_OP_WAIT: nothing opened yet; ``requested`` holds
        the keys). A tab's refusal raises RuntimeError with its reason. With no browser tab connected (a headless
        server) it is refused before anything is queued: split panels are a view of the browser; genotype_groups()
        has the groups' reads."""
        options.pop("as_dataframe", None)
        reply = self.genotype_groups(refs, as_dataframe=False, **options)
        live = self._live_genotype(reply)
        if not live:
            return self._no_informative(reply)
        # (a combination no read holds opens no panel: never ranked, counted or reported, Codex m2 #10)
        combos = [r for r in reply.get("table") or [] if r.get("kind") == "combo"
                  and sum(int(v or 0) for v in (r.get("counts") or {}).values()) > 0]
        if groups is None:
            ranked = sorted(combos, key=lambda r: -sum((r.get("counts") or {}).values()))
            keys = [r["key"] for r in ranked[:max(0, int(top))]]
        else:
            want = [groups] if isinstance(groups, str) else list(groups)
            keys = []
            for w in want:
                hit = next((r for r in combos if r["key"] == w or r["label"] == w), None)
                if hit is None:
                    raise ValueError(f"No genotype group {w!r}: the groups are " + ", ".join(r["label"] for r in combos))
                keys.append(hit["key"])
        if not keys:
            raise ValueError("Tick at least one group.")
        # one panel per ticked group per pooled dataset, as the browser opens them (utils/splitPanels.ts
        # openSplitPanels: a group with no reads in a dataset is still its panel there; Codex audit 63 G3 #19)
        panels = len(keys) * max(1, len(live))
        if panels > self.SPLIT_HARD_LIMIT:
            raise ValueError(f"{panels} panels is too many: at most {self.SPLIT_HARD_LIMIT} at a time. Lower top or pass "
                             "fewer groups.")
        if panels > max(1, min(self.SPLIT_HARD_LIMIT, int(max_panels))):
            raise ValueError(f"This opens {panels} panels (more than {max_panels}). Pass max_panels={panels} to open "
                             "them (the dialog asks the same).")
        op_id, ack = self._genotype_op("split", reply, reply["title"], keys, wait=wait)
        out = self._genotype_op_result(reply, ack, wait, op_id)
        if ack is None:
            return {**out, "opened": [], "panels": 0, "panel_ids": [], "requested": keys}
        ids = [str(x) for x in ack.get("panel_ids") or []]
        # the groups the tab opened panels for (its acknowledgement names them), never what was asked (Codex m2 #10)
        opened = set(str(k) for k in ack.get("group_keys") or [])
        return {**out, "opened": [k for k in keys if k in opened], "panels": len(ids), "panel_ids": ids, "requested": keys}

    # -- Quantify by selection: variant refs under the browser's policy (api/features.ts withVariantPolicy)

    VARIANT_STATE_TYPE_IDS = ("var.sv", "var.snp", "var.diff", "graph.bubble")

    def _with_variant_policy(self, refs: list, policy, conflict_options=None, snp_params=None) -> list:
        """Variant refs' hub hits with the policy (and the SV row's conflict rules, the SNP read filters) in their
        stateSpec, as the browser's states requests carry them; other refs, and every ref without a policy, as they
        are."""
        if not isinstance(policy, dict):
            return refs
        out = []
        for r in refs:
            hit = r.get("hub_hit") or r.get("hubHit")
            variant = r.get("kind") in self.VARIANT_REF_KINDS or (isinstance(hit, dict) and hit.get("typeId") in self.VARIANT_STATE_TYPE_IDS)
            if variant and isinstance(hit, dict) and isinstance(hit.get("stateSpec"), dict):
                spec = {**hit["stateSpec"], "policy": dict(policy)}
                if conflict_options:
                    spec["conflict_options"] = conflict_options
                if isinstance(snp_params, dict) and snp_params:
                    spec["snp_params"] = dict(snp_params)
                r = {**{k: v for k, v in r.items() if k != "hubHit"}, "hub_hit": {**hit, "stateSpec": spec}}
            out.append(r)
        return out

    # ---------- end of the variants (3.2.1) section ----------

    def __repr__(self):
        headless = getattr(self, '_headless_proc', None) is not None
        try:
            status = self.get_status()
            return (f"BrowserClient(url='{self.url}', "
                    f"datasets={status.get('datasets', 0)}, "
                    f"chroms={status.get('chroms', 0)}"
                    f"{', headless=True' if headless else ''})")
        except Exception:
            return f"BrowserClient(url='{self.url}', connected=False)"


# Convenience function
def connect(url: str = "http://localhost:8000") -> BrowserClient:
    """
    Connect to a running FiberBrowser.
    
    Args:
        url: Browser server URL (default: http://localhost:8000)
    
    Returns:
        BrowserClient instance
    """
    return BrowserClient(url)


class QuantifyResult(dict):
    """BrowserClient.quantify's reply (a dict: result, tsv, header, ...). ``figure()`` is a refusal with a message: a
    Quantify table's bars are drawn by the browser's card, not by the headless figure."""

    def __init__(self, reply: dict, figure_message: str):
        super().__init__(reply)
        self._figure_message = figure_message

    def figure(self, *args, **kwargs):
        raise NotImplementedError(self._figure_message)


class HubRequestError(RuntimeError):
    """A feature-hub request the server refused: its HTTP ``status``, the server's message (``detail``) and the
    ``path``."""

    def __init__(self, status: int, detail: str, path: str = ""):
        super().__init__(f"{detail} (HTTP {status}{', ' + path if path else ''})")
        self.status, self.detail, self.path = int(status), detail, path


class NfrPackUnavailable(RuntimeError):
    """The server has no NFR analysis pack: NFR families (find_nfrs, get_nfrs, get_nfr_pairs) are not available."""
