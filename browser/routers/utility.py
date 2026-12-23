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


def _dataset_key_paths(d) -> tuple:
    pool = getattr(d, "read_pool", None)
    if isinstance(pool, dict) and hasattr(d, "logical_paths"):
        return (
            tuple(str(p) for p in (d.logical_paths() or ())),
            pool.get("membership_digest"),
            pool.get("generation"),
        )
    return tuple(str(p) for p in (getattr(d, "paths", None) or ()))


def _dataset_revision(d) -> str:
    """A dataset's revision (files and live-lift identity: map, settings), recomputed at most every 30 s per
    dataset object: it stats files and map payloads, too much for every tab's heartbeat."""
    import time

    now = time.monotonic()
    # A re-configured live lift is a new config object (services/lift/registration.update_settings): a new key.
    key = (str(getattr(d, "id", "")), id(d), id(getattr(d, "live_lift", None)), _dataset_key_paths(d))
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


def datasets_key_from_items(dataset_items: list[tuple[str, object]]) -> str:
    """Compute datasets_key from a pre-snapshotted ``[(id, dataset), ...]`` list strictly outside ``state_lock`` (R9-M01)."""
    import hashlib

    items = sorted(
        (str(d_id), _dataset_key_paths(d), _dataset_revision(d))
        for d_id, d in dataset_items
    )
    return hashlib.sha1(repr(items).encode()).hexdigest()[:12]


def datasets_key(state) -> str:
    """A short key of the server's loaded datasets: IDs, files and each dataset's revision (its files' size and
    mtime and its live-lift identity: map and settings; at most 30 s old). It changes when a dataset is added,
    removed, replaced or re-configured, also by another tab or a script, so an open page can notice without listing
    them. A re-configured live lift (a new config object) or other files are picked up at once; a file rewritten in
    place within 30 s."""
    return datasets_key_from_items(list((getattr(state, "datasets", None) or {}).items()))


def _cached_datasets_key(state) -> str | None:
    """Fast-path datasets key when every loaded dataset already has a fresh cached revision
    (zero disk stat, zero threadpool hop). Returns None if any dataset needs a fresh stat."""
    import hashlib
    import time

    now = time.monotonic()
    items = []
    for d_id, d in list((getattr(state, "datasets", None) or {}).items()):
        key_paths = _dataset_key_paths(d)
        key = (str(getattr(d, "id", "")), id(d), id(getattr(d, "live_lift", None)), key_paths)
        hit = _REVISIONS.get(key)
        if not hit or now - hit[0] >= _REVISION_TTL_S:
            return None
        items.append((str(d_id), key_paths, hit[1]))
    items.sort()
    return hashlib.sha1(repr(items).encode()).hexdigest()[:12]


# Bound cached dataset keys strictly to (id(state), workspace_generation, mutation_rev) so a heartbeat
# timeout after workspace replacement or dataset mutation NEVER leaks an older generation's dataset key (R16-M03).
_LAST_DATASETS_KEY: dict[tuple[int, int, int], str] = {}


def _remember_datasets_key(state_id: int, ws_gen: int, mut_rev: int, ds_key: str) -> None:
    if len(_LAST_DATASETS_KEY) >= 512:
        for old_k in list(_LAST_DATASETS_KEY.keys())[:256]:
            _LAST_DATASETS_KEY.pop(old_k, None)
    _LAST_DATASETS_KEY[(int(state_id), int(ws_gen), int(mut_rev))] = str(ds_key)


@router.post("/api/tabs/heartbeat")
async def tab_heartbeat(
    request: Request,
    tab: str = Query(..., max_length=64),
    window_id: str | None = Query(None, max_length=64),
    visible: bool | None = Query(None),
):
    """An open browser tab checking in; keeps the server alive. ``datasets``: the loaded datasets' key (a page
    compares it with the last one it saw; ``null`` with ``datasets_timed_out: true`` when a fresh key could not
    be computed within the timeout for the current generation/revision). ``activity``: lock-free snapshot of
    running server operations, with monotonic ``activity_rev`` so out-of-order responses never overwrite newer
    polling progress. Also reports lock-free workspace generation, read-settings revision, checkpoint revision
    and pending checkpoint bridge ops."""
    import asyncio
    import time
    from services.checkpoints import note_browser_tab, pending_checkpoint_op
    from services.read_auxiliary_endpoint import read_settings_revision
    from services.server_activity import activity_response_payload, peek_request_state
    from services.workspace_generation import (
        active_checkpoint_id,
        checkpoint_revision,
        published_workspace_metadata,
        workspace_generation,
        workspace_mutation_rev,
    )

    refusal = lifecycle_refusal(request)
    if refusal is not None:
        return refusal
    if tab in _closed_tabs:  # a report sent just before the page closed
        return {"ok": False}
    from services.checkpoint_schema import CheckpointRefusalError, check_lab_session_identity
    try:
        check_lab_session_identity(request)
    except CheckpointRefusalError as exc:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())
    _tab_last_seen[tab] = time.monotonic()
    # Resolve existing state lock-free on the event loop (never blocks behind AnyIO workers or creates sessions).
    state, _, _ = peek_request_state(request)
    datasets_timed_out = False
    if state is None:
        ds_key: str | None = ""
        ws_gen = 1
        rs_rev = 0
        cp_rev = 0
        active_cp = None
        pending_op = None
    else:
        note_browser_tab(state, tab, window_id=window_id, visible=visible)
        pub = published_workspace_metadata(state)
        if pub.get("publishing") and "datasets_key" in pub:
            # R15-M06: While workspace publication is in flight, return ALL heartbeat fields coherently
            # from the pre-publication snapshot (never mixing masked generation with live replacement datasets/revisions).
            ws_gen = pub["workspace_generation"]
            cp_rev = pub["checkpoint_revision"]
            active_cp = pub["active_checkpoint_id"]
            rs_rev = int(pub.get("read_settings_revision", 0))
            ds_key = str(pub.get("datasets_key") or "")
            pending_op = None
        else:
            ws_gen = pub["workspace_generation"]
            mut_rev = workspace_mutation_rev(state)
            rs_rev = read_settings_revision(state)
            cp_rev = pub["checkpoint_revision"]
            active_cp = pub["active_checkpoint_id"]
            pending_op = None if pub["publishing"] else pending_checkpoint_op(state)
            ds_key = _cached_datasets_key(state)
            if ds_key is None:
                try:
                    ds_key = await asyncio.wait_for(asyncio.to_thread(datasets_key, state), timeout=0.25)
                except asyncio.TimeoutError:
                    exact_hit = _LAST_DATASETS_KEY.get((id(state), int(ws_gen), int(mut_rev)))
                    if exact_hit is not None:
                        ds_key = exact_hit
                    else:
                        ds_key = None
                        datasets_timed_out = True
            # Re-check published metadata after off-loop datasets_key so a replacement or dataset mutation
            # that entered publication or completed mid-heartbeat never pairs stale datasets_key with a new gen/rev (R15-M06, R16-M03).
            pub2 = published_workspace_metadata(state)
            mut_rev2 = workspace_mutation_rev(state)
            if pub2.get("publishing") and "datasets_key" in pub2:
                ws_gen = pub2["workspace_generation"]
                cp_rev = pub2["checkpoint_revision"]
                active_cp = pub2["active_checkpoint_id"]
                rs_rev = int(pub2.get("read_settings_revision", 0))
                ds_key = str(pub2.get("datasets_key") or "")
                pending_op = None
                datasets_timed_out = False
            elif pub2["workspace_generation"] != ws_gen or mut_rev2 != mut_rev:
                ws_gen = pub2["workspace_generation"]
                mut_rev = mut_rev2
                cp_rev = pub2["checkpoint_revision"]
                active_cp = pub2["active_checkpoint_id"]
                rs_rev = read_settings_revision(state)
                pending_op = None if pub2["publishing"] else pending_checkpoint_op(state)
                datasets_timed_out = False
                ds_key2 = _cached_datasets_key(state)
                if ds_key2 is None:
                    try:
                        ds_key2 = await asyncio.wait_for(asyncio.to_thread(datasets_key, state), timeout=0.25)
                    except asyncio.TimeoutError:
                        exact_hit2 = _LAST_DATASETS_KEY.get((id(state), int(ws_gen), int(mut_rev)))
                        if exact_hit2 is not None:
                            ds_key2 = exact_hit2
                        else:
                            ds_key2 = None
                            datasets_timed_out = True
                ds_key = ds_key2
            # Final coherence validation on the response itself (R17-M01): if a workspace replacement or
            # dataset mutation also raced with the second computation, NEVER emit another generation's key!
            pub3 = published_workspace_metadata(state)
            mut_rev3 = workspace_mutation_rev(state)
            if pub3.get("publishing") and "datasets_key" in pub3:
                ws_gen = pub3["workspace_generation"]
                cp_rev = pub3["checkpoint_revision"]
                active_cp = pub3["active_checkpoint_id"]
                rs_rev = int(pub3.get("read_settings_revision", 0))
                ds_key = str(pub3.get("datasets_key") or "")
                pending_op = None
                datasets_timed_out = False
            elif pub3["workspace_generation"] != ws_gen or mut_rev3 != mut_rev:
                ws_gen = pub3["workspace_generation"]
                mut_rev = mut_rev3
                cp_rev = pub3["checkpoint_revision"]
                active_cp = pub3["active_checkpoint_id"]
                rs_rev = read_settings_revision(state)
                pending_op = None if pub3["publishing"] else pending_checkpoint_op(state)
                # R18-M01: Consult ONLY an exact (state, generation, mutation_rev) cache entry in the
                # terminal fallback — NEVER call unqualified _cached_datasets_key(state) which could race
                # with a third workspace replacement and return a newer generation's key!
                exact_hit3 = _LAST_DATASETS_KEY.get((id(state), int(ws_gen), int(mut_rev)))
                if exact_hit3 is not None:
                    ds_key = exact_hit3
                    datasets_timed_out = False
                else:
                    ds_key = None
                    datasets_timed_out = True
            elif isinstance(ds_key, str) and ds_key and not datasets_timed_out:
                _remember_datasets_key(id(state), ws_gen, mut_rev, ds_key)
    act_payload = activity_response_payload(request)
    resp = {
        "ok": True,
        "datasets": ds_key,
        "activity": act_payload["activities"],
        "activity_rev": act_payload["rev"],
        "activity_server_id": act_payload["server_id"],
        "workspace_generation": ws_gen,
        "read_settings_revision": rs_rev,
        "checkpoint_revision": cp_rev,
        "active_checkpoint_id": active_cp,
        "pending_checkpoint_op": pending_op,
    }
    if datasets_timed_out:
        resp["datasets_timed_out"] = True
    return resp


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

    # Add datasets (covers both CLI and drag-and-drop loaded datasets); never pass private
    # materialized read-pool scratch BAMs as permanent --dataset arguments.
    added_any_ds = False
    for ds_id in state.dataset_order:
        ds = state.datasets[ds_id]
        if getattr(ds, "read_pool", None):
            continue
        paths = ",".join(ds.paths)
        label = ds.label or ds_id
        cmd.extend(["--dataset", f"{paths}:{label}"])
        added_any_ds = True

    # If no non-pool datasets, run standalone
    if not added_any_ds:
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
