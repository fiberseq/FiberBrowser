"""The app's own settings and its update check (owner only: not on a public server, a lab server or a remote
device; services/public_mode_guard.py, services/lab/auth.py, services/remote_access.py).

- ``GET /api/app/info``: the build, which FiberHMM runs (and why), the update settings and what can sign in to
  GitHub (never a token).
- ``POST /api/app/fiberhmm``: the app's FiberHMM choice (bundled or a custom source tree); takes effect at the
  next start. ``POST .../fiberhmm/install`` verifies and activates an overlay for the next start;
  ``GET .../fiberhmm/update`` reports progress; ``POST .../revert`` selects bundled and ``POST .../restart``
  relaunches after session autosave. All are owner-only.
- ``GET /api/app/update``: the update check (``startup=1``: the quiet check at startup; ``force=1``: not cached).
- ``POST /api/app/update/settings``: the check at startup, the manifest address, the repository.
- ``POST`` / ``DELETE /api/app/update/token``: a GitHub token kept in the OS keychain.
- ``POST /api/app/update/download``, ``GET`` it, ``POST .../cancel``, ``POST /api/app/update/open``.
- ``POST /api/app/update/install`` stages a verified update; ``POST .../restart`` hands it off after autosave.
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from state.dependencies import get_state
from models.requests import PerformanceModeRequest

router = APIRouter(tags=["app"])


@router.get("/api/app/performance")
def get_performance(state=Depends(get_state)):
    from services.performance import diagnostics
    return diagnostics(state)


@router.post("/api/app/performance")
def set_performance(request: PerformanceModeRequest, state=Depends(get_state)):
    from services import app_settings
    from services.performance import apply_machine_mode, clean_custom_overrides, effective_mode, machine_hardware
    mode = request.mode
    tier = request.browser_tier
    hardware = machine_hardware()
    try:
        custom = clean_custom_overrides(request.custom, hardware) if mode == 'custom' else {}
        effective_mode(mode, hardware, tier, custom)
        if request.persist:
            app_settings.update('performance', {'mode': mode, 'custom': custom})
        return apply_machine_mode(state, mode, tier, custom=custom)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/api/app/performance/release_caches")
def release_performance_caches(state=Depends(get_state)):
    from services.performance import diagnostics, release_caches
    release_caches(state)
    return diagnostics(state)


def _info() -> dict:
    from services import app_settings, app_update, github_auth, fiberhmm_update
    from services.app_build import build_info, is_packaged, platform_key
    from services.fiberhmm_runtime import describe_fiberhmm, fiberhmm_selection
    from version import __version__
    config = app_update.channel_config()
    return {
        "version": __version__,
        "packaged": is_packaged(),
        "build": build_info(),
        "platform": platform_key(),
        "fiberhmm": {**fiberhmm_selection(), "running": describe_fiberhmm(),
                     "pip_command": fiberhmm_update.pip_command()},
        "updates": {**app_settings.load()["updates"], "channel": config["channel"], "source": config["source"],
                    "where": config["manifest_url"] or " or ".join(config["repos"]),
                    "manifest_from": config["manifest_from"], "private": config["private"],
                    "disabled": app_update.disabled_reason(), "pip_command": app_update.PIP_COMMAND,
                    # Unset, the check at startup follows the kind of run (on in an app, off in a source run).
                    "check_at_startup_default": app_settings.default_check_at_startup(),
                    "check_at_startup_set": app_settings.check_at_startup_is_set()},
        "auth": github_auth.auth_status() if config["private"] else None,
        "downloads": _downloads_info(),
    }


def _downloads_info() -> dict:
    """The download size warning (services/http_download.py): the threshold in force, the default, and
    whether FIBERBROWSER_DOWNLOAD_WARN_BYTES sets it for this run."""
    import os
    from services import app_settings, http_download
    return {"warn_bytes": http_download.warn_bytes(), "default": http_download.DEFAULT_WARN_BYTES,
            "saved": app_settings.load()["downloads"]["warn_bytes"],
            "env": bool(os.environ.get(http_download.WARN_BYTES_ENV, "").strip())}


@router.post("/api/app/downloads")
async def set_download_settings(request: dict):
    """``{"warn_bytes": n}``: the download size warning in bytes (0: off; null: the default, 4 GB)."""
    from services import app_settings
    try:
        await asyncio.to_thread(app_settings.update, "downloads", request if isinstance(request, dict) else {})
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return await asyncio.to_thread(_info)


@router.get("/api/app/info")
async def app_info():
    return await asyncio.to_thread(_info)


@router.post("/api/app/fiberhmm")
async def set_fiberhmm(request: dict):
    from services import app_settings
    from services.fiberhmm_runtime import _valid_source_tree, missing_features, package_version
    source = request.get("source")
    if source not in ("bundled", "custom"):
        raise HTTPException(status_code=422, detail="Choose bundled or custom; overlays require a verified install.")
    path = str(request.get("custom_path") or "").strip()
    report = None
    if source == "custom":
        if not path:
            raise HTTPException(status_code=422, detail="Choose the FiberHMM source folder.")
        root = _valid_source_tree(path)
        if root is None:
            raise HTTPException(status_code=422, detail=f"{path} is not a FiberHMM source tree "
                                                        "(no fiberhmm/ package in it).")
        missing = missing_features(root / "fiberhmm")
        report = {"path": str(root), "version": package_version(root / "fiberhmm"), "missing": missing}
    try:
        values = {"source": source} if source != "custom" else {"source": source, "custom_path": path}
        await asyncio.to_thread(app_settings.update, "fiberhmm", values)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    info = await asyncio.to_thread(_info)
    return {**info, "checked": report}


@router.get("/api/app/update")
async def update_check(startup: bool = False, force: bool = False):
    from services import app_update, fiberhmm_update
    app, fiberhmm = await asyncio.gather(
        asyncio.to_thread(app_update.check, startup=startup, force=force),
        asyncio.to_thread(fiberhmm_update.check, startup=startup, force=force))
    return {**app, "fiberhmm": fiberhmm}


@router.post("/api/app/update/settings")
async def update_settings(request: dict):
    from services import app_settings, app_update
    try:
        await asyncio.to_thread(app_settings.update, "updates", request)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    app_update.forget_check()
    return await asyncio.to_thread(_info)


@router.post("/api/app/update/token")
async def set_token(request: dict):
    from services import app_update, github_auth
    token = str(request.get("token") or "").strip()
    if not github_auth.valid_token(token):
        raise HTTPException(status_code=422, detail="That doesn't look like a GitHub token.")
    try:
        await asyncio.to_thread(github_auth.token_store().set, token)
    except github_auth.GitHubError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    app_update.forget_check()
    return {"auth": await asyncio.to_thread(github_auth.auth_status)}


@router.delete("/api/app/update/token")
async def delete_token():
    from services import app_update, github_auth
    await asyncio.to_thread(github_auth.token_store().delete)
    app_update.forget_check()
    return {"auth": await asyncio.to_thread(github_auth.auth_status)}


@router.post("/api/app/update/download")
async def start_download():
    from services import app_update
    try:
        return await asyncio.to_thread(app_update.start_download)
    except app_update.UpdateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/api/app/update/download")
async def download_status():
    from services import app_update
    return app_update.download_status()


@router.post("/api/app/update/download/cancel")
async def cancel_download():
    from services import app_update
    try:
        return app_update.cancel_download()
    except app_update.UpdateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/api/app/update/install")
async def install_update():
    from services import app_update
    try:
        return await asyncio.to_thread(app_update.start_install)
    except app_update.UpdateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/api/app/update/restart")
async def restart_update():
    from services import app_update
    try:
        return await asyncio.to_thread(app_update.restart_install)
    except app_update.UpdateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/api/app/update/open")
async def open_download():
    from services import app_update
    try:
        return await asyncio.to_thread(app_update.open_download)
    except app_update.UpdateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/api/app/fiberhmm/update")
async def fiberhmm_update_status():
    from services import fiberhmm_update
    # Off the event loop (audit 63 C-23): the job's lock is short-held, but a poll must never stall other requests.
    return await asyncio.to_thread(fiberhmm_update.status)


@router.post("/api/app/fiberhmm/install")
async def install_fiberhmm():
    from services import fiberhmm_update
    try:
        return await asyncio.to_thread(fiberhmm_update.start_install)
    except fiberhmm_update.UpdateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/api/app/fiberhmm/install/cancel")
async def cancel_fiberhmm_install(install: Optional[int] = None):
    """Stop the install while its wheel downloads or before it is activated: nothing is changed. Polled status
    (``GET .../fiberhmm/update``) then says ``cancelled``."""
    from services import fiberhmm_update
    # Off the event loop: an activation in progress holds the updater's lock (the cancel then waits for it).
    # ``install``: the install the Cancel was pressed for (its status's ``install``); a retry is left alone.
    return await asyncio.to_thread(fiberhmm_update.cancel_install, install)


@router.post("/api/app/fiberhmm/revert")
async def revert_fiberhmm():
    from services import fiberhmm_update
    try:
        return await asyncio.to_thread(fiberhmm_update.revert)
    except fiberhmm_update.UpdateError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/api/app/fiberhmm/restart")
async def restart_fiberhmm():
    from services import fiberhmm_update
    try:
        return await asyncio.to_thread(fiberhmm_update.restart)
    except (ValueError, OSError, RuntimeError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
