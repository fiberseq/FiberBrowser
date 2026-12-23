"""Progress and cancel for a registry genome's downloads while a blocking request loads them.

``/api/load_genome``, ``/api/genome/reset_annotation`` ("Reset to hg38 genes"), a recent genome's open and a panel
genome's attachment download the genome's FASTA and annotation inside one blocking request. They run inside
``tracking(genome_id)``: every ``http_download.fetch`` in that context reports its bytes here (received, the
``Content-Length`` total when the server sends one, a recent rate), and the loaders name their stages
(``downloading``, ``decompressing``, ``indexing``) and which file (``sequence`` or ``genes``). The page polls
``status(genome_id)`` while its request is pending and ``cancel(genome_id)`` stops the download at its next chunk
(``http_download.DownloadCancelled``): the partial file is removed and the loaded reference stays as it was.

One entry per genome, process-wide (the download lock is per cache file, so two loads of one genome share the
download): a second request for the same genome joins the running entry, and a cancel stops both. The request's
own answer decides the outcome (``cancelled``); the entry is only what the bar shows. ``_LOCK`` is a leaf: nothing
is read or written under it, and it is never held while taking another lock, so a status poll or a cancel never
waits for the download.
"""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Optional

_LOCK = threading.Lock()
_ENTRIES: dict[str, dict] = {}
_current: ContextVar = ContextVar("fiberbrowser_download_progress", default=None)
# A request's own token (``download_token`` on its URL, DownloadTokenMiddleware): its status and Cancel name the run
# that request joined, never a later run of the same genome (audit 63 C-22).
_request_token: ContextVar = ContextVar("fiberbrowser_download_token", default=None)
_BY_TOKEN: "OrderedDict[tuple, dict]" = OrderedDict()
_PRECANCELLED: "OrderedDict[tuple, float]" = OrderedDict()
MAX_TOKENS = 512
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def clean_token(value) -> Optional[str]:
    """A request token exactly as given (letters, digits, ``_.-``; at most 64), else None."""
    text = "" if value is None else str(value)
    return text if _TOKEN_RE.fullmatch(text) else None   # fullmatch: "$" would admit a trailing newline


# Each genome's runs are numbered once, never reused: a pre-cancelled request's own run takes a number too, so a
# later run never shares it (a delayed ``cancel(run=)`` names one run only; audit 63 o1).
_RUN_SEQ: dict[str, int] = {}


def _next_run(key: str) -> int:
    _RUN_SEQ[key] = max(_RUN_SEQ.get(key, 0), (_ENTRIES.get(key) or {}).get("run", 0)) + 1
    return _RUN_SEQ[key]


@contextmanager
def request_token(value):
    """Code inside runs for the request ``value`` names (see ``tracking``)."""
    token = _request_token.set(clean_token(value))
    try:
        yield
    finally:
        _request_token.reset(token)


# A pending cancel is kept this long (a request starts its download within seconds of its cancel, or never).
PRECANCEL_TTL = 600.0
# Hard ceiling on either table: past it the oldest entry goes even when still live (memory, not correctness).
MAX_TOKENS_HARD = 8 * MAX_TOKENS


def _live(value) -> bool:
    """A table value that must outlive the soft bound: a run still downloading, or a recent pending cancel."""
    if isinstance(value, dict):
        return value.get("state") in ("running", "cancelling")
    return time.time() - float(value) < PRECANCEL_TTL


def _bounded(table: OrderedDict, key, value) -> None:
    """Remember ``key``; past ``MAX_TOKENS`` the oldest finished entries go first, a live one (a running download's
    token, a recent pending cancel) only past ``MAX_TOKENS_HARD`` (audit 63 g1: a busy server never forgets a live
    token, so its Cancel still reaches its download)."""
    table[key] = value
    table.move_to_end(key)
    if len(table) <= MAX_TOKENS:
        return
    for old in [k for k, v in table.items() if k != key and not _live(v)]:
        if len(table) <= MAX_TOKENS:
            break
        del table[old]
    while len(table) > MAX_TOKENS_HARD:
        table.popitem(last=False)


class InvalidDownloadToken(ValueError):
    """A ``download_token`` that is not a token: refused, never read as "no token" (which means every run)."""


def _checked_token(value) -> Optional[str]:
    if value is None:
        return None
    token = clean_token(value)
    if token is None:
        raise InvalidDownloadToken("download_token must be 1-64 letters, digits, '_', '.' or '-'")
    return token


class DownloadTokenMiddleware:
    """``?download_token=`` on a genome request: the downloads it starts or joins are reported and cancelled under it."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("query_string"):
            return await self.app(scope, receive, send)
        from urllib.parse import parse_qs
        # Parsed, then looked up: an encoded key (download%5Ftoken) is the same key.
        query = parse_qs(scope.get("query_string", b"").decode("utf-8", "replace"), keep_blank_values=True)
        values = query.get("download_token")
        if values is None:
            return await self.app(scope, receive, send)
        raw = values[0]
        if len(set(values)) > 1 or clean_token(raw) is None:
            # Read as no token, the request's Cancel and status would name every run of the genome: refused.
            from starlette.responses import JSONResponse
            response = JSONResponse({"detail": str(InvalidDownloadToken(
                "download_token must be 1-64 letters, digits, '_', '.' or '-'"))}, status_code=400)
            return await response(scope, receive, send)
        with request_token(raw):
            await self.app(scope, receive, send)

# The rate is the bytes received over the last RATE_WINDOW seconds (a slow link's rate moves; a whole-download
# average would hide a stall).
RATE_WINDOW = 5.0
# A callback (headless callers) hears of byte progress at most this often; stage changes always.
CALLBACK_INTERVAL = 0.25


class _Tracker:
    __slots__ = ("key", "entry", "cancel_event", "callback", "last_callback")

    def __init__(self, key: str, entry: dict, cancel_event: threading.Event, callback):
        self.key, self.entry, self.cancel_event, self.callback = key, entry, cancel_event, callback
        self.last_callback = 0.0


def _public(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if not k.startswith("_")}


def display_url(url: Optional[str]) -> Optional[str]:
    """The URL as status shows it: scheme, host and path only. A mirror's credentials (``user:pass@``) or signed
    query (``?token=``) never leave the server, the progress route being readable on a public server."""
    if not url:
        return None
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(str(url))
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
    except ValueError:
        return None
    if not parts.scheme or not host:
        return None
    return f"{parts.scheme}://{host}{parts.path}"


def status(key: str, token: Optional[str] = None) -> dict:
    """The genome's download as the bar shows it: ``state`` (``idle``: none since start-up, ``running``,
    ``cancelling``, ``finished``), ``stage``, ``item`` (``sequence`` / ``genes``), ``bytes``, ``total`` (None when
    the server does not say), ``rate`` (bytes/s over the last few seconds), ``url``, ``started``, ``run``.
    ``token``: the run the request with that token joined (``idle`` until it starts), never a later one."""
    token = _checked_token(token)
    with _LOCK:
        entry = _BY_TOKEN.get((key, token)) if token else _ENTRIES.get(key)
        return _public(entry) if entry else {"genome_id": key, "state": "idle"}


def cancel(key: str, run: Optional[int] = None, token: Optional[str] = None) -> dict:
    """Stop the genome's running download at its next chunk (or before its next stage). Nothing running: a no-op.
    ``run`` (the ``run`` its status showed): only that download; a Cancel that arrives after it ended never stops a
    later one. ``token`` (the request's own ``download_token``): only the run that request joined; given before the
    request started its download, the request is cancelled when it does."""
    token = _checked_token(token)
    with _LOCK:
        if token:
            entry = _BY_TOKEN.get((key, token))
            if entry is None:
                _bounded(_PRECANCELLED, (key, token), time.time())
                return {"genome_id": key, "state": "idle", "cancel_pending": True}
        else:
            entry = _ENTRIES.get(key)
        if entry and run is not None and entry.get("run") != int(run):
            entry = None
        if entry and entry["state"] in ("running", "cancelling"):
            entry["_cancel"].set()
            entry["state"] = "cancelling"
    return status(key, token)


def _emit(tracker: _Tracker, force: bool) -> None:
    if tracker.callback is None:
        return
    now = time.monotonic()
    if not force and now - tracker.last_callback < CALLBACK_INTERVAL:
        return
    tracker.last_callback = now
    with _LOCK:
        snapshot = _public(tracker.entry)
    try:
        tracker.callback(snapshot)
    except Exception as exc:   # noqa: BLE001 - a callback's own failure never stops the download
        from services.http_download import DownloadCancelled
        if isinstance(exc, DownloadCancelled):
            tracker.cancel_event.set()
            raise
        print(f"  WARNING: download progress callback failed: {exc}")


@contextmanager
def tracking(key: str, *, label: Optional[str] = None, callback: Optional[Callable[[dict], None]] = None):
    """Report this context's downloads under ``key`` (a registry genome id). ``callback(status)`` (optional, for
    Python callers) hears of each stage and, at most every ``CALLBACK_INTERVAL`` s, of the bytes; it may raise
    ``http_download.DownloadCancelled`` to stop. Nested inside another ``tracking`` of the same key, it reuses it."""
    outer = _current.get()
    if outer is not None and outer.key == key and callback is None:
        yield outer
        return
    with _LOCK:
        token = _request_token.get()
        precancelled = bool(token) and _PRECANCELLED.pop((key, token), None) is not None
        entry = _ENTRIES.get(key)
        if precancelled:
            # Cancelled before its download started: a run of its own, stopped at its first chunk. It never joins
            # (and so never stops) a download another request started after that Cancel (audit 63 g1).
            entry = {"genome_id": key, "label": label or key, "state": "cancelling", "stage": "starting",
                     "item": None, "url": None, "bytes": 0, "total": None, "rate": None, "started": time.time(),
                     "run": _next_run(key), "_users": 1, "_cancel": threading.Event(),
                     "_samples": deque()}
            entry["_cancel"].set()
            if _ENTRIES.get(key) is None or _ENTRIES[key]["state"] not in ("running", "cancelling"):
                _ENTRIES[key] = entry
        elif entry is not None and entry["state"] == "running":
            entry["_users"] += 1        # a second request for the same genome: one bar, one cancel
        else:
            # None yet, the last one over, or one being cancelled (a request made after that Cancel is not
            # cancelled by it): a new run. Trackers of the cancelled one keep their own entry.
            entry = {"genome_id": key, "label": label or key, "state": "running", "stage": "starting",
                     "item": None, "url": None, "bytes": 0, "total": None, "rate": None, "started": time.time(),
                     "run": _next_run(key), "_users": 1, "_cancel": threading.Event(),
                     "_samples": deque()}
            _ENTRIES[key] = entry
        if token:
            _bounded(_BY_TOKEN, (key, token), entry)
        cancel_event = entry["_cancel"]
    tracker = _Tracker(key, entry, cancel_event, callback)
    token = _current.set(tracker)
    try:
        yield tracker
    finally:
        _current.reset(token)
        with _LOCK:
            entry["_users"] -= 1
            if entry["_users"] <= 0:
                entry["state"] = "finished"
                entry["cancelled"] = cancel_event.is_set()
                entry["finished"] = time.time()
                entry["_samples"] = deque()


def active() -> Optional[_Tracker]:
    return _current.get()


def cancelled() -> bool:
    """This context's download was cancelled (a loader checks before it publishes anything)."""
    tracker = _current.get()
    return bool(tracker is not None and tracker.cancel_event.is_set())


def check() -> None:
    """Raise ``DownloadCancelled`` when this context's download was cancelled."""
    if cancelled():
        from services.http_download import DownloadCancelled
        raise DownloadCancelled("cancelled")


def stage(name: str, item: Optional[str] = None) -> None:
    """The loader enters a stage (``downloading``, ``decompressing``, ``indexing``) of ``item`` (``sequence`` /
    ``genes``). A cancel requested before it stops here."""
    tracker = _current.get()
    if tracker is None:
        return
    check()
    with _LOCK:
        entry = tracker.entry
        entry["stage"] = name
        if item is not None:
            entry["item"] = item
        if name == "downloading":
            # A new file: the previous one's bytes, total and host are not this one's (until its first chunk).
            entry.update(bytes=0, total=None, url=None, rate=None)
            entry["_url"] = None
            entry["_samples"] = deque()
        else:
            entry["rate"] = None
    _emit(tracker, force=True)


def report(url: str, received: int, total: int) -> None:
    """``http_download.fetch``'s per-chunk report: ``received`` bytes on disk, ``total`` (-1: not announced)."""
    tracker = _current.get()
    if tracker is None:
        return
    check()
    now = time.monotonic()
    with _LOCK:
        entry = tracker.entry
        samples: deque = entry["_samples"]
        if entry.get("_url") != url or received < (entry["bytes"] or 0):
            samples.clear()            # another file (genes after the sequence) or another mirror: a new count
        entry["_url"] = url
        entry["url"] = display_url(url)
        entry["stage"] = "downloading"
        entry["bytes"] = int(received)
        entry["total"] = int(total) if total is not None and int(total) >= 0 else None
        samples.append((now, int(received)))
        while len(samples) > 2 and now - samples[0][0] > RATE_WINDOW:
            samples.popleft()
        first_t, first_b = samples[0]
        entry["rate"] = (int(received) - first_b) / (now - first_t) if now - first_t >= 0.5 else entry["rate"]
    _emit(tracker, force=received == 0)


def _reset_for_tests() -> None:
    with _LOCK:
        _ENTRIES.clear()
        _BY_TOKEN.clear()
        _PRECANCELLED.clear()
        _RUN_SEQ.clear()
