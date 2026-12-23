"""Miscellaneous utility endpoints (new window, etc.).

Extracted from server.py.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from state.dependencies import get_dafc_state, get_state
from services.remote_access import lifecycle_refusal
from services.runtime import get_public_mode
from utils.ports import check_port_in_use

import sys

router = APIRouter(tags=["utility"])
_pending_shutdown_task = None

# Open browser tabs report in every TAB_HEARTBEAT_S seconds (browsers slow
# timers in background tabs to about once a minute, so a tab counts as open
# for TAB_ALIVE_S after its last report). Closing a tab starts a monitor that
# shuts the server down once no open tab remains; a reload registers a new
# page id well within that time. The monitor's check needs no open tab AND no
# tab closed in the last SHUTDOWN_CHECK_S: otherwise a check landing between a
# reload's close report and the new page's first report stopped the server.
#
# Only the owner's own tabs count (services/remote_access.py): a tab of
# another device (a phone through tailscale serve, a laptop on the Wi-Fi)
# never registers, never closes and never stops the server.
#
# FIBERBROWSER_KEEP_RUNNING=1 turns the auto-stop off (a shared test server: a script's or another person's tab
# closing must not stop it while the owner's own tab is in the background or frozen by the browser).
TAB_HEARTBEAT_S = 10
TAB_ALIVE_S = 150
SHUTDOWN_CHECK_S = 15
_tab_last_seen: dict[str, float] = {}
_closed_tabs: set[str] = set()
_last_tab_closed = float("-inf")  # time.monotonic() of the last close report


def _live_tabs(now: float) -> list[str]:
    horizon = now - TAB_ALIVE_S
    return [tab for tab, seen in _tab_last_seen.items() if seen >= horizon]


def keep_running() -> bool:
    """The auto-stop is off (FIBERBROWSER_KEEP_RUNNING): only Quit, Ctrl+C or a signal stop the server."""
    from services.diagnostics import env_flag_enabled
    return env_flag_enabled("FIBERBROWSER_KEEP_RUNNING")


def _should_shut_down(now: float) -> bool:
    """No tab open, and none closed within SHUTDOWN_CHECK_S (a reloading page reports in again in that time)."""
    if keep_running():
        return False
    return not _live_tabs(now) and now - _last_tab_closed >= SHUTDOWN_CHECK_S


_REVISIONS: dict = {}
_REVISION_TTL_S = 30.0


def _dataset_revision(d) -> str:
    """A dataset's revision (files and live-lift identity: map, settings), recomputed at most every 30 s per
    dataset object: it stats files and map payloads, too much for every tab's heartbeat."""
    import time

    now = time.monotonic()
    # A re-configured live lift is a new config object (services/lift/registration.update_settings): a new key.
    key = (str(getattr(d, "id", "")), id(d), id(getattr(d, "live_lift", None)), tuple(getattr(d, "paths", None) or ()))
    hit = _REVISIONS.get(key)
    if hit and now - hit[0] < _REVISION_TTL_S:
        return hit[1]
    try:
        from services.graph_panel.reads import dataset_revision
        rev = dataset_revision(d)
    except Exception:  # noqa: BLE001 - a dataset whose files went missing still has a key
        rev = "?"
    _REVISIONS[key] = (now, rev)
    if len(_REVISIONS) > 512:
        for k in sorted(_REVISIONS, key=lambda k: _REVISIONS[k][0])[:256]:
            _REVISIONS.pop(k, None)
    return rev


def datasets_key(state) -> str:
    """A short key of the server's loaded datasets: IDs, files and each dataset's revision (its files' size and
    mtime and its live-lift identity: map and settings; at most 30 s old). It changes when a dataset is added,
    removed, replaced or re-configured, also by another tab or a script, so an open page can notice without listing
    them. A re-configured live lift (a new config object) or other files are picked up at once; a file rewritten in
    place within 30 s."""
    import hashlib

    items = sorted((str(d_id), tuple(str(p) for p in (getattr(d, "paths", None) or ())), _dataset_revision(d))
                   for d_id, d in list((getattr(state, "datasets", None) or {}).items()))
    return hashlib.sha1(repr(items).encode()).hexdigest()[:12]


def _cached_datasets_key(state) -> str | None:
    """Fast-path datasets key when every loaded dataset already has a fresh cached revision
    (zero disk stat, zero threadpool hop). Returns None if any dataset needs a fresh stat."""
    import hashlib
    import time

    now = time.monotonic()
    items = []
    for d_id, d in list((getattr(state, "datasets", None) or {}).items()):
        key = (str(getattr(d, "id", "")), id(d), id(getattr(d, "live_lift", None)), tuple(getattr(d, "paths", None) or ()))
        hit = _REVISIONS.get(key)
        if not hit or now - hit[0] >= _REVISION_TTL_S:
            return None
        items.append((str(d_id), tuple(str(p) for p in (getattr(d, "paths", None) or ())), hit[1]))
    items.sort()
    return hashlib.sha1(repr(items).encode()).hexdigest()[:12]


_LAST_DATASETS_KEY: dict[int, tuple[object, str]] = {}
_KEY_REFRESH_INFLIGHT: dict[int, object] = {}


def _get_last_datasets_key(skey: int, state) -> str:
    entry = _LAST_DATASETS_KEY.get(skey)
    if entry is None:
        return ""
    ref, val = entry
    if ref is not None and ref() is None:
        _LAST_DATASETS_KEY.pop(skey, None)
        return ""
    return val


def _set_last_datasets_key(skey: int, state, val: str) -> None:
    import weakref
    from services.server_activity import unwrap_owner_state
    root = unwrap_owner_state(state)
    ref = None
    if root is not None:
        try:
            ref = weakref.ref(root)
        except TypeError:
            ref = None
    _LAST_DATASETS_KEY[skey] = (ref, val)
    if len(_LAST_DATASETS_KEY) > 512:
        dead = [k for k, (r, _) in _LAST_DATASETS_KEY.items() if r is not None and r() is None]
        for k in dead:
            _LAST_DATASETS_KEY.pop(k, None)
        while len(_LAST_DATASETS_KEY) > 512:
            _LAST_DATASETS_KEY.pop(next(iter(_LAST_DATASETS_KEY)), None)


def _schedule_datasets_key_refresh(skey: int, state):
    """Singleflight off-loop datasets_key refresh per live state token."""
    import asyncio
    existing = _KEY_REFRESH_INFLIGHT.get(skey)
    if existing is not None and not existing.done():
        return existing
    loop = asyncio.get_running_loop()

    async def _refresh() -> str:
        try:
            val = await asyncio.to_thread(datasets_key, state)
            if val:
                _set_last_datasets_key(skey, state, val)
            return val or ""
        except Exception:
            return ""
        finally:
            if _KEY_REFRESH_INFLIGHT.get(skey) is task:
                _KEY_REFRESH_INFLIGHT.pop(skey, None)

    task = loop.create_task(_refresh())
    _KEY_REFRESH_INFLIGHT[skey] = task
    return task


@router.post("/api/tabs/heartbeat")
async def tab_heartbeat(request: Request, tab: str = Query(..., max_length=64)):
    """An open browser tab checking in; keeps the server alive. ``datasets``: the loaded datasets' key (a page
    compares it with the last one it saw). ``activity``: lock-free snapshot of running server operations, with
    monotonic ``activity_rev`` and ``activity_server_id`` so out-of-order responses never overwrite newer progress."""
    import asyncio
    import time
    from services.server_activity import activity_response_payload, peek_request_state, state_key_for

    refusal = lifecycle_refusal(request)
    if refusal is not None:
        return refusal
    if tab in _closed_tabs:  # a report sent just before the page closed
        return {"ok": False}
    _tab_last_seen[tab] = time.monotonic()
    # Resolve existing state lock-free on the event loop (never blocks behind AnyIO workers or creates sessions).
    state, skey, _ = peek_request_state(request)
    if state is None:
        ds_key = ""
    else:
        if skey is None:
            skey = state_key_for(state)
        ds_key = _cached_datasets_key(state)
        if ds_key is not None:
            if skey is not None and ds_key:
                _set_last_datasets_key(skey, state, ds_key)
        else:
            prev_key = _get_last_datasets_key(skey, state) if skey is not None else ""
            task = _schedule_datasets_key_refresh(skey, state) if skey is not None else None
            if prev_key:
                # Stale cache with a known fallback: answer immediately and let the singleflight task refresh.
                ds_key = prev_key
            elif task is not None:
                # First heartbeat for a state: wait briefly so fast local stats answer right away without stalling.
                try:
                    ds_key = await asyncio.wait_for(asyncio.shield(task), timeout=0.05)
                except asyncio.TimeoutError:
                    ds_key = ""
            else:
                ds_key = ""
    act_payload = activity_response_payload(request)
    return {
        "ok": True,
        "datasets": ds_key,
        "activity": act_payload["activities"],
        "activity_rev": act_payload["rev"],
        "activity_server_id": act_payload["server_id"],
    }


@router.get("/api/shutdown", operation_id="shutdown_get")
@router.post("/api/shutdown", operation_id="shutdown_post")
async def shutdown(request: Request, tab: str | None = Query(None, max_length=64)):
    """A tab closed: shut down once no other tab is open. No-op in public mode;
    owner only (a tab of another device never counts)."""
    import asyncio
    import os
    import signal
    import time

    global _pending_shutdown_task, _last_tab_closed
    if get_public_mode():
        return {"message": "Shutdown disabled in public mode"}
    refusal = lifecycle_refusal(request)
    if refusal is not None:
        return refusal
    _last_tab_closed = time.monotonic()
    if tab:
        _tab_last_seen.pop(tab, None)
        _closed_tabs.add(tab)
    if keep_running():
        return {"message": "Auto-stop is off (FIBERBROWSER_KEEP_RUNNING); staying up"}
    if _pending_shutdown_task is None or _pending_shutdown_task.done():
        async def monitor():
            global _pending_shutdown_task
            while True:
                await asyncio.sleep(SHUTDOWN_CHECK_S)
                if _should_shut_down(time.monotonic()):
                    print("=== No browser tabs open; shutting down ===", flush=True)
                    os.kill(os.getpid(), signal.SIGTERM)
                    return

        print(f"\n=== A tab closed; the server stops once no tab is open (checked every {SHUTDOWN_CHECK_S}s) ===", flush=True)
        _pending_shutdown_task = asyncio.create_task(monitor())
    others = _live_tabs(time.monotonic())
    if others:
        return {"message": f"{len(others)} other tab(s) open; staying up"}
    return {"message": "Shutting down unless a tab reconnects..."}


@router.post("/api/quit")
async def quit_server(request: Request):
    """Stop the server now (the Quit button). Disabled in public mode; owner only."""
    import asyncio
    import os
    import signal

    if get_public_mode():
        return {"success": False, "message": "Quit is disabled in public mode"}
    refusal = lifecycle_refusal(request)
    if refusal is not None:
        return refusal

    async def stop():
        await asyncio.sleep(0.5)  # let this reply reach the page first
        print("\n=== Quit from the browser; shutting down ===", flush=True)
        os.kill(os.getpid(), signal.SIGTERM)

    asyncio.get_running_loop().create_task(stop())
    return {"success": True, "message": "Stopping"}


@router.get("/api/cancel_shutdown", operation_id="cancel_shutdown_get")
@router.post("/api/cancel_shutdown", operation_id="cancel_shutdown_post")
async def cancel_shutdown(request: Request):
    """Compatibility: a reloaded page now simply reports in as an open tab."""
    refusal = lifecycle_refusal(request)
    if refusal is not None:
        return refusal
    return {"message": "Open tabs keep the server running"}


@router.post("/api/new-window")
async def launch_new_window(state=Depends(get_state), dafc_state=Depends(get_dafc_state)):
    """Spawn a new FiberBrowser instance on a different port; answer once it listens."""
    # 1. Find free port
    new_port = None
    # Set by the CLI launcher; a server started another way (uvicorn, tests,
    # a per-session state) has none.
    base_port = int(getattr(state, "port", None) or 8000)
    for candidate in range(base_port + 1, base_port + 100):
        # A port another launch has picked but its server hasn't bound yet is taken too.
        if candidate not in _STARTING_PORTS and check_port_in_use(candidate) is None:
            new_port = candidate
            break
    if new_port is None:
        return {"error": "No available port found"}
    _STARTING_PORTS.add(new_port)
    try:
        return await _launch_new_window(state, dafc_state, new_port)
    finally:
        _STARTING_PORTS.discard(new_port)


# Ports of /api/new-window launches whose server is still starting.
_STARTING_PORTS: set[int] = set()


async def _launch_new_window(state, dafc_state, new_port: int):
    import asyncio
    import subprocess as _sp

    # 2. Reconstruct command from current state
    cmd = [sys.executable, sys.argv[0]]

    # Add datasets (covers both CLI and drag-and-drop loaded datasets)
    for ds_id in state.dataset_order:
        ds = state.datasets[ds_id]
        paths = ",".join(ds.paths)
        label = ds.label or ds_id
        cmd.extend(["--dataset", f"{paths}:{label}"])

    # If no datasets, run standalone
    if not state.dataset_order:
        cmd.append("--standalone")

    # Add GTF if loaded
    if state.gtf_path:
        cmd.extend(["--gtf", state.gtf_path])

    # Add FASTA if loaded
    if state.fasta_path:
        cmd.extend(["--fasta", state.fasta_path])

    # Add cool file if loaded
    if dafc_state.cool_file:
        cmd.extend(["--cool", dafc_state.cool_file])

    # Add port
    cmd.extend(["--port", str(new_port), "--no-open"])  # the calling tab opens it

    # 3. Spawn subprocess (detached, won't die with parent). It gets its own
    # access token, which the returned URL carries (services/local_auth.py).
    import os as _os
    import secrets as _secrets
    from services.local_auth import auth_enabled, tokened_url
    env = dict(_os.environ)
    # Only this port: a child that found it taken would move to the next one, and the page would open this
    # address on whatever server holds it. Taken: the child exits, and this answers with the error.
    env["FIBERBROWSER_PORT_MIN"] = env["FIBERBROWSER_PORT_MAX"] = str(new_port)
    url = f"http://localhost:{new_port}/"
    child_token = None
    if auth_enabled():
        child_token = _secrets.token_urlsafe(32)
        env["FIBERBROWSER_TOKEN"] = child_token
        url = tokened_url(url, child_token)
    else:
        cmd.append("--no-token")
    proc = _sp.Popen(cmd, start_new_session=True, env=env,
                      stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)

    # 4. Answer once the new server listens, so the page opens a window that loads
    # (a fixed delay opened it before a slow start had bound the port).
    ready, code = await wait_for_new_window_server(proc, new_port, token=child_token)
    if code is not None:
        return {"error": f"The new window's server stopped while starting (exit code {code})."}
    if not ready:
        # Not opened: the address may now be another server's (it took the port first). The child is stopped
        # before its port is released, so a retry can't start a second server on it.
        await asyncio.to_thread(_stop_child, proc)
        return {"error": f"The new window's server did not answer within {int(NEW_WINDOW_READY_TIMEOUT_S)} s "
                         f"(port {new_port}, process {proc.pid}).", "port": new_port, "pid": proc.pid,
                "ready": False}
    return {"url": url, "port": new_port, "pid": proc.pid, "ready": True}


NEW_WINDOW_READY_TIMEOUT_S = 90.0


def _stop_child(proc, timeout: float = 5.0) -> None:
    """Stop a child that never answered (and reap it)."""
    try:
        proc.terminate()
        proc.wait(timeout)
    except Exception:  # noqa: BLE001 - already gone, or a fake process in tests
        try:
            proc.kill()
            proc.wait(timeout)
        except Exception:  # noqa: BLE001
            pass


def _child_answers(port: int, token: str | None) -> bool:
    """The server on ``port`` is the child: it accepts the child's own token (any
    listener, for a child started without one)."""
    from utils.ports import something_listens
    if not something_listens(port):
        return False
    if not token:
        return True
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None  # the token goes to this port only

    # No proxy (an HTTP proxy without a loopback exemption would see the token), no redirects.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/status",
                                     headers={"X-FiberBrowser-Token": token})
    try:
        with opener.open(request, timeout=2) as response:
            return response.status == 200
    except Exception:  # noqa: BLE001 - refused, 401/3xx, or not HTTP at all: not the child
        return False


async def wait_for_new_window_server(proc, port: int, timeout: float | None = None,
                                     interval: float = 0.25, token: str | None = None) -> tuple[bool, int | None]:
    """(ready, exit code): wait until the child answers on ``port`` (with ``token``,
    when it has one: another server on the port doesn't count), the process exits
    (its code), or ``timeout`` (default NEW_WINDOW_READY_TIMEOUT_S) passes."""
    import asyncio
    import time as _time
    deadline = _time.monotonic() + (NEW_WINDOW_READY_TIMEOUT_S if timeout is None else timeout)
    while True:
        # Exit first: a listener on the port after the child exited is someone else's.
        poll = getattr(proc, "poll", None)
        code = poll() if callable(poll) else None
        if code is not None:
            return False, code
        if await asyncio.to_thread(_child_answers, port, token):
            return True, None
        if _time.monotonic() >= deadline:
            return False, None
        await asyncio.sleep(interval)
