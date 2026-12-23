"""Independent, dependency-free FiberHMM wheel overlays outside the signed app.

Only explicit owner actions write files/settings. Checks share the app update
preferences and TTLs; failures are logged and silent in the UI.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from email.parser import BytesParser
from importlib import metadata
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, build_opener

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from services import app_build, app_settings, app_update
from services import fiberhmm_runtime as runtime

PYPI_JSON_URL = "https://pypi.org/pypi/fiberhmm/json"
log = logging.getLogger(__name__)
# ``_lock`` guards the job, the offer and the last check only, and is held for moments: a status poll never waits for
# the network or for an activation (audit 63 C-23). ``_check_lock`` serialises PyPI checks (held across the network);
# ``_change_lock`` serialises changes on disk (activation, revert, restart).
_lock = threading.Lock()
_check_lock = threading.Lock()
_change_lock = threading.Lock()
_install_seq = 0
_last: dict | None = None
_last_at = 0.0
_offer: dict | None = None
_job = {"state": "idle"}
# Cancel for the wheel download of the current install: a new Event per install (``_job['install']`` names it), so a
# Cancel meant for one install never stops a retry.
_install_cancel = threading.Event()
# The wheel download reads and reports in blocks of this size.
_DOWNLOAD_BLOCK = 64 << 10
MAX_WHEEL = 128 << 20


class UpdateError(ValueError):
    pass


def minimum_version() -> str:
    # A packaged build records its floor (packaging/write_build_info.py); otherwise this source's requirement.
    floor = re.search(r">=([0-9.]+)", runtime.FIBERHMM_REQUIREMENT)
    return str((app_build.build_info() or {}).get("fiberhmm_min_version") or (floor.group(1) if floor else "3.2.2"))


def tested_below() -> str:
    """The first FiberHMM version this build was not tested with: a packaged build's frozen value
    (packaging/write_build_info.py), else this source's ``fiberhmm_runtime.FIBERHMM_TESTED_BELOW``."""
    value = str((app_build.build_info() or {}).get("fiberhmm_tested_below") or runtime.FIBERHMM_TESTED_BELOW)
    try:
        Version(value)
    except InvalidVersion:
        value = runtime.FIBERHMM_TESTED_BELOW
    return value


def pip_command() -> str:
    # The tested range (the package's install pin, FIBERHMM_REQUIREMENT, stays <4 for pip users).
    return f'pip install -U "fiberhmm[consensus]>={minimum_version()},<{tested_below()}"'


def bundled_version() -> str:
    """The FiberHMM a packaged app bundles ('' for pip installs and source runs, which have no overlays)."""
    if not app_build.is_packaged():
        return ""
    return str(runtime._default_version(runtime.default_package_dir()) or "")


def superseded_by_bundled(version: str) -> bool:
    """An overlay no newer than the bundled FiberHMM, e.g. 3.1.2's FiberHMM 3.3.0 update in an app bundling 3.3.1: the
    bundled one runs, and the overlay is treated like any overlay this app no longer loads."""
    bundled = bundled_version()
    try:
        return bool(bundled) and Version(version) <= Version(bundled)
    except InvalidVersion:
        return False


# Overlays this process installed or repaired (verified): pending until restart whatever the saved choice says.
_INSTALLED_THIS_PROCESS: set = set()


def supported(version: str) -> bool:
    """A FiberHMM release this app offers and loads as an overlay: stable, at least the app's minimum, below the
    version it was tested up to, and newer than the FiberHMM it bundles."""
    try:
        if not isinstance(version, str):
            return False
        v = Version(version)
        # Only the normalized spelling (audit 63 B-M13): "v3.3.2" or "3.3.2-1" parse, but no overlay folder is named
        # so and overlay_site refuses them; kept as "previous", they would block installs and reverts.
        if str(v) != version:
            return False
        return (not v.is_prerelease and not v.is_devrelease and
                Version(minimum_version()) <= v < Version(tested_below()) and not superseded_by_bundled(version))
    except InvalidVersion:
        return False


def unsupported_reason(version: str) -> str:
    """Why a stored overlay version does not load in this app (one phrase)."""
    try:
        v = Version(version)
    except InvalidVersion:
        return "invalid overlay setting"
    if v >= Version(tested_below()):
        return f"this app is tested with FiberHMM below {tested_below()}"
    if v < Version(minimum_version()):
        return f"this app needs FiberHMM {minimum_version()} or newer"
    if superseded_by_bundled(version):
        bundled = bundled_version()
        return f"the bundled FiberHMM {bundled} is {'newer' if v < Version(bundled) else 'the same version'}"
    return "invalid overlay setting"


def overlay_name(name: str) -> bool:
    """Whether a folder name is an overlay version folder (of this or any other app version)."""
    try:
        return str(Version(name)) == name and bool(re.fullmatch(r"[A-Za-z0-9.+!-]+", name))
    except InvalidVersion:
        return False


def overlays_dir() -> Path:
    return app_settings.settings_path().parent / "fiberhmm"


def overlay_site(version: str) -> Path:
    if not supported(version) or str(Version(version)) != version or not re.fullmatch(r"[A-Za-z0-9.+!-]+", version):
        raise UpdateError("Unsupported FiberHMM overlay version.")
    return overlays_dir() / version / "site"


def _url_ok(url: str) -> bool:
    parsed = urlparse(url)
    # Loopback HTTP is for offline tests; release downloads must use TLS.
    return parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"))


class _CheckedRedirect(HTTPRedirectHandler):
    """Validates every redirect hop before it is followed, not only the first and final URLs: a plaintext hop in
    the middle of a chain would let an attacker substitute the release index (wheel URLs and their hashes)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _url_ok(newurl):
            raise UpdateError("Unsafe FiberHMM download redirect.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(*handlers):
    return build_opener(_CheckedRedirect, *handlers)


def urlopen(url: str, timeout: float):
    return _opener().open(url, timeout=timeout)


def _read_url(url: str, limit: int, progress=None) -> bytes:
    """The body of ``url`` (at most ``limit`` bytes). ``progress(received, total)`` (total None when the server
    does not say) hears of each block; it may raise ``UpdateError`` to stop."""
    if not _url_ok(url):
        raise UpdateError("The FiberHMM download must use HTTPS.")
    with urlopen(url, timeout=8) as response:
        if not _url_ok(response.geturl()):
            raise UpdateError("Unsafe FiberHMM download redirect.")
        if progress is None:
            data = response.read(limit + 1)
        else:
            length = getattr(response, "headers", {}).get("Content-Length") if hasattr(response, "headers") else None
            total = int(length) if length is not None and str(length).strip().isdigit() else None
            parts, received = [], 0
            progress(0, total)
            while received <= limit:
                block = response.read(min(_DOWNLOAD_BLOCK, limit + 1 - received))
                if not block:
                    break
                parts.append(block)
                received += len(block)
                progress(received, total)
            data = b"".join(parts)
    if len(data) > limit:
        raise UpdateError("FiberHMM download exceeds its size limit.")
    return data


def _python_ok(requires_python) -> bool:
    if not requires_python:
        return True
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    try:
        return SpecifierSet(str(requires_python)).contains(".".join(map(str, sys.version_info[:3])))
    except InvalidSpecifier:
        return False


def select_releases(data: dict) -> list[dict]:
    """Every offerable wheel in a PyPI project JSON, newest first: stable, in this app's tested range, not yanked,
    a pure py3-none-any wheel with a sha256 over HTTPS, and a file-level Requires-Python this Python meets."""
    candidates = []
    for version, files in data.get("releases", {}).items():
        if not supported(version):
            continue
        for entry in files:
            if entry.get("yanked") or entry.get("packagetype") != "bdist_wheel":
                continue
            if not _python_ok(entry.get("requires_python")):
                continue
            try:
                name, wheel_version, _, tags = parse_wheel_filename(entry.get("filename", ""))
            except ValueError:
                continue
            digest = entry.get("digests", {}).get("sha256", "")
            if (name != "fiberhmm" or wheel_version != Version(version) or
                    not any(str(tag) == "py3-none-any" for tag in tags) or
                    not re.fullmatch(r"[a-fA-F0-9]{64}", digest) or not _url_ok(entry.get("url", ""))):
                continue
            candidates.append({"version": str(wheel_version), "url": entry["url"], "sha256": digest.lower(),
                               "filename": entry["filename"]})
            break
    return sorted(candidates, key=lambda e: Version(e["version"]), reverse=True)


def select_release(data: dict) -> dict | None:
    candidates = select_releases(data)
    return candidates[0] if candidates else None


def release_json_url(version: str) -> str:
    """PyPI's per-release JSON (its ``info`` has the release's requires_dist and requires_python)."""
    base = PYPI_JSON_URL[:-len("/json")] if PYPI_JSON_URL.endswith("/json") else PYPI_JSON_URL.rstrip("/")
    return f"{base}/{version}/json"


def release_unmet(version: str) -> list[str]:
    """What the bundled environment lacks for one release, from its PyPI metadata (before anything is offered or
    downloaded). Raises when the metadata can't be read (the check then answers 'unavailable')."""
    info = json.loads(_read_url(release_json_url(version), 8 << 20)).get("info") or {}
    if str(info.get("version") or version) != version:
        raise UpdateError(f"PyPI metadata for FiberHMM {version} names another version.")
    return requirements_unmet(info.get("requires_dist") or [], info.get("requires_python"))


def check(*, startup=False, force=False) -> dict:
    global _last, _last_at, _offer
    selection = runtime.fiberhmm_selection()
    base = {"current": selection["version"], "packaged": app_build.is_packaged(), "pip_command": pip_command(),
            "blocked": bool(os.environ.get("FIBERHMM_SOURCE_DIR") or
                            app_settings.load()["fiberhmm"]["source"] == "custom")}
    if app_update.disabled_reason() or (startup and not app_settings.load()["updates"]["check_at_startup"]):
        return {**base, "status": "disabled"}
    with _check_lock:
        now = time.monotonic()
        with _lock:
            last, last_at = _last, _last_at
        ttl = app_update.FAILURE_TTL_S if last and last["status"] == "unavailable" else app_update.SUCCESS_TTL_S
        if not force and last and now - last_at < ttl:
            return {**last, **base}
        offer = None
        try:
            current = Version(base["current"] or "0")
            # An overlay installed and selected but not yet running (before the restart) is not offered again. Only
            # a choice saved since this process started counts: an overlay this process was started with and could
            # not load (damaged; the bundled FiberHMM runs instead) stays on offer, so installing it again repairs it.
            stored = app_settings.load()["fiberhmm"]
            restart_needed = bool((selection.get("app_choice") or {}).get("restart_needed"))
            # An overlay installed (or repaired) by this process is pending too, even when the saved choice equals the
            # one the process started with (audit 63 B-M13: a repaired damaged overlay is not offered again).
            overlay = stored.get("overlay_version") if isinstance(stored.get("overlay_version"), str) else ""
            restart_needed = restart_needed or (bool(overlay) and overlay in _INSTALLED_THIS_PROCESS)
            pending = overlay if stored.get("source") == "updated" and restart_needed else ""
            if pending and supported(pending) and Version(pending) > current:
                current = Version(pending)
                base = {**base, "pending_restart": pending}
            candidate, held_back = None, None
            for entry in select_releases(json.loads(_read_url(PYPI_JSON_URL, 8 << 20))):
                if Version(entry["version"]) <= current:
                    break
                # A packaged app installs FiberHMM alone over its bundled environment: offer only a release whose
                # declared dependencies and Python that environment already meets (pip users' pip resolves them).
                unmet = release_unmet(entry["version"]) if base["packaged"] else []
                if unmet:
                    held_back = held_back or {"version": entry["version"], "unmet": unmet}
                    continue
                candidate = entry
                break
            available = candidate is not None
            offer = candidate if available else None
            result = {**base, "status": "update_available" if available else "up_to_date",
                      "tested_below": tested_below()}
            if available:
                result["latest"] = candidate["version"]
                choice = stored
                # The person went back to the bundled FiberHMM from this very release: still offered in Settings and
                # the update dialog, but not announced again at every start.
                result["reverted"] = (choice.get("source") == "bundled" and
                                      choice.get("previous_overlay_version") == candidate["version"])
            if held_back:
                result["needs_app_update"] = held_back
        except Exception as error:
            log.warning("FiberHMM update check failed: %s", error)
            result = {**base, "status": "unavailable"}
            offer = None
        with _lock:
            _offer = offer
            _last, _last_at = result, now
        return dict(result)


def _allow_changes() -> None:
    if not app_build.is_packaged():
        raise UpdateError(pip_command())
    if os.environ.get("FIBERHMM_SOURCE_DIR") or app_settings.load()["fiberhmm"]["source"] == "custom":
        raise UpdateError("FIBERHMM_SOURCE_DIR or Custom path is set; that FiberHMM takes precedence.")


def bundled_versions() -> dict[str, str]:
    """Ignore overlay distribution metadata, even after this process selected one."""
    root = overlays_dir().resolve()
    paths = [p for p in sys.path if not Path(p or ".").resolve().is_relative_to(root)]
    installed = {}
    for distribution in metadata.distributions(path=paths):
        name = distribution.metadata.get("Name")
        if name:
            installed.setdefault(canonicalize_name(name), distribution.version)
    return installed


def requirements_unmet(requires_dist, requires_python=None) -> list[str]:
    """The Requires-Dist entries (base and the ``consensus`` extra) and Requires-Python the bundled environment
    does not meet."""
    installed = bundled_versions()
    missing = []
    for text in requires_dist or []:
        try:
            req = Requirement(str(text))
        except Exception:
            missing.append(str(text))
            continue
        if req.marker and not any(req.marker.evaluate({"extra": extra}) for extra in ("", "consensus")):
            continue
        version = installed.get(canonicalize_name(req.name))
        if req.url or version is None or not req.specifier.contains(version, prereleases=True):
            missing.append(str(text))
    if requires_python and not _python_ok(requires_python):
        missing.append("Python " + str(requires_python))
    return missing


def unmet_requirements(info) -> list[str]:
    return requirements_unmet(info.get_all("Requires-Dist", []), info.get("Requires-Python"))


def _unpack(data: bytes, site: Path, version: str):
    """Install only FiberHMM's pure wheel contents, with no pip or dependencies."""
    with zipfile.ZipFile(io.BytesIO(data)) as wheel:
        entries = wheel.infolist()
        metadata_entries = [e for e in entries if re.fullmatch(r"fiberhmm-[^/]+\.dist-info/METADATA", e.filename)]
        if len(metadata_entries) != 1:
            raise UpdateError("The wheel has no unique FiberHMM METADATA.")
        info = BytesParser().parsebytes(wheel.read(metadata_entries[0]))
        if canonicalize_name(info.get("Name", "")) != "fiberhmm" or Version(info.get("Version", "0")) != Version(version):
            raise UpdateError("The wheel's identity does not match the release.")
        wheel_info = BytesParser().parsebytes(wheel.read(metadata_entries[0].filename.replace("METADATA", "WHEEL")))
        if wheel_info.get("Root-Is-Purelib", "").lower() != "true" or "py3-none-any" not in wheel_info.get_all("Tag", []):
            raise UpdateError("FiberHMM must be a py3-none-any pure Python wheel.")
        if sum(e.file_size for e in entries) > 512 << 20:
            raise UpdateError("The FiberHMM wheel expands beyond its size limit.")
        for entry in entries:
            path = PurePosixPath(entry.filename)
            if (not path.parts or path.is_absolute() or ".." in path.parts or "\\" in entry.filename or
                    stat.S_ISLNK(entry.external_attr >> 16) or
                    path.parts[0] not in ("fiberhmm", metadata_entries[0].filename.split("/")[0])):
                raise UpdateError("The FiberHMM wheel contains an unsafe path.")
        missing = unmet_requirements(info)
        if missing:
            raise UpdateError(f"FiberHMM {version} needs a newer FiberBrowser app; update the app")
        wheel.extractall(site)


def status() -> dict:
    with _lock:
        return dict(_job)


def start_install() -> dict:
    global _install_cancel, _install_seq
    _allow_changes()
    with _lock:
        if _job["state"] == "installing":
            # Another request's install: this request joined it, never started it (a Cancel pressed for this request
            # before it answered must not stop that install; audit 63 e1).
            return {**_job, "joined": True}
        if _job["state"] == "reverting":
            raise UpdateError("Wait for the switch to the bundled FiberHMM to finish.")
        if _job["state"] == "restarting":
            # Restart launches its helper outside the job's lock: an install now would be lost when it lands
            # (or overwritten by its failure; audit 63 o1).
            raise UpdateError("FiberBrowser is restarting.")
        if not _offer:
            raise UpdateError("Check for a newer FiberHMM first.")
        offer = dict(_offer)
        _install_seq += 1
        _install_cancel = threading.Event()
        _job.clear()
        _job.update(state="installing", version=offer["version"], stage="downloading", received=0, total=None,
                    install=_install_seq)
        threading.Thread(target=_install, args=(offer, _install_cancel, _install_seq), daemon=True,
                         name="fiberhmm-update").start()
        return dict(_job)


def cancel_install(install: int | None = None) -> dict:
    """Stop an install while its wheel downloads or before it is activated (nothing is changed). An install already
    activating, or none running: nothing happens. ``install`` (its status's ``install``): only that install; a Cancel
    that arrives after it ended never stops a retry."""
    with _lock:
        if install is not None and _job.get("install") != int(install):
            return dict(_job)
        if _job.get("state") == "installing" and not _job.get("activating"):
            _install_cancel.set()
            _job["cancelling"] = True
        return dict(_job)


class _Cancelled(UpdateError):
    pass


def _install_progress(received: int, total) -> None:
    """The install's wheel download: bytes into the job (polled by the page), and its Cancel."""
    if _install_cancel.is_set():
        raise _Cancelled("FiberHMM update cancelled. Nothing was changed.")
    with _lock:
        _job.update(received=int(received), total=total)


def _install(offer: dict, cancel_event: threading.Event | None = None, seq: int | None = None) -> None:
    version = offer["version"]
    stage = None
    cancel_event = cancel_event or _install_cancel
    try:
        data = _read_url(offer["url"], MAX_WHEEL, progress=_install_progress)
        if cancel_event.is_set():
            raise _Cancelled("FiberHMM update cancelled. Nothing was changed.")
        with _lock:
            _job.update(stage="checking")
        if hashlib.sha256(data).hexdigest() != offer["sha256"]:
            raise UpdateError("FiberHMM SHA-256 mismatch; download rejected.")
        target = overlay_site(version).parent
        target.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".install-", dir=target.parent))
        site = stage / "site"
        _unpack(data, site, version)
        error = runtime.check_overlay(site, version)
        if error:
            raise UpdateError(f"FiberHMM compatibility check failed: {error}")
        # Recheck overrides after the download, immediately before activation. From here a Cancel does nothing
        # (``activating``); the work on disk holds ``_change_lock``, not the job's lock, so status polls answer.
        with _lock:
            if cancel_event.is_set():
                raise _Cancelled("FiberHMM update cancelled. Nothing was changed.")
            _job["activating"] = True
        with _change_lock:
            _allow_changes()
            if target.exists():
                error = runtime.check_overlay(target / "site", version)
                if error:
                    active = runtime.fiberhmm_selection()
                    if active['source'] == 'updated' and runtime._app_choice()[2] == version:
                        raise UpdateError("Use bundled FiberHMM and restart before repairing this overlay.")
                    # Keep the damaged copy until its verified replacement is
                    # installed. A failed rename restores it without touching
                    # the user's selection or any running overlay.
                    damaged = stage.with_name(stage.name + '.broken')
                    os.replace(target, damaged)
                    try:
                        os.replace(stage, target)
                    except Exception:
                        os.replace(damaged, target)
                        raise
                    stage = None
                    shutil.rmtree(damaged, ignore_errors=True)
            else:
                os.replace(stage, target)
                stage = None
            stored = app_settings.load()["fiberhmm"]
            previous = stored.get("overlay_version", "")
            running = runtime._APP_CHOICE
            if running and running[0] == "updated" and running[2] != version:
                previous = running[2]
            if previous == version:
                previous = stored.get("previous_overlay_version", "")
            # An overlay this app can't load (one an earlier app installed below today's minimum) is not one to go
            # back to: no previous, and the next start prunes it.
            app_settings.update("fiberhmm", {"source": "updated", "overlay_version": version,
                                             "previous_overlay_version": previous if supported(previous) else ""})
            _INSTALLED_THIS_PROCESS.add(version)
            prune()
            outcome = dict(state="ready", version=version, message="FiberHMM update saved. Restart FiberBrowser to use it.")
    except _Cancelled as error:
        outcome = dict(state="cancelled", version=version, message=str(error))
    except Exception as error:
        log.warning("FiberHMM update rejected: %s", error)
        outcome = dict(state="needs_app_update" if "needs a newer FiberBrowser" in str(error) else "error",
                       version=version, message=str(error))
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)
        with _lock:
            _job.pop("activating", None)
            _job.pop("cancelling", None)
            _job.update(outcome)
            if seq is not None:
                _job["install"] = seq


def prune() -> None:
    choice = app_settings.load()["fiberhmm"]
    # Only string versions (audit 63 B-M13: a stored list or number must not stop startup pruning).
    keep = {v for v in (choice.get("overlay_version"), choice.get("previous_overlay_version")) if isinstance(v, str)}
    # A running process still uses its previous selection until restart.
    if runtime._APP_CHOICE and runtime._APP_CHOICE[0] == "updated" and len(runtime._APP_CHOICE) > 2:
        keep.add(runtime._APP_CHOICE[2])
    try:
        folders = list(overlays_dir().iterdir()) if overlays_dir().is_dir() else []
    except OSError as error:
        log.warning("Could not list FiberHMM overlays: %s", error)
        return
    for folder in folders:
        # Any version folder: also overlays an earlier app installed that this one can no longer load.
        if folder.name not in keep and overlay_name(folder.name) and folder.is_dir() and not folder.is_symlink():
            try:
                shutil.rmtree(folder)
            except OSError as error:
                log.warning("Could not prune FiberHMM overlay %s: %s", folder.name, error)


def revert() -> dict:
    _allow_changes()
    with _change_lock:
        with _lock:
            if _job["state"] in ("installing", "reverting"):
                raise UpdateError("Wait for the FiberHMM installation to finish.")
            if _job["state"] == "restarting":
                raise UpdateError("FiberBrowser is restarting.")
            # Marked under the job's lock: an install can't start while the settings change (start_install refuses).
            before = dict(_job)
            _job.clear()
            _job.update(state="reverting")
        try:
            choice = app_settings.load()["fiberhmm"]
            previous = choice.get("overlay_version") or choice.get("previous_overlay_version", "")
            app_settings.update("fiberhmm", {"source": "bundled", "overlay_version": "",
                                             "previous_overlay_version": previous if supported(previous) else ""})
            prune()
        except BaseException:
            with _lock:
                _job.clear()
                _job.update(before)
            raise
        with _lock:
            _job.clear()
            _job.update(state="ready", message="Bundled FiberHMM selected. Restart FiberBrowser to use it.")
            return dict(_job)


def restart() -> dict:
    _allow_changes()
    from services.app_install import launch_restart
    with _lock:
        if _job["state"] == "restarting":
            return dict(_job)
        if _job["state"] in ("installing", "reverting"):
            # A revert mid-way would mark the job ready after the helper launched: a second restart (audit 63 g1).
            raise UpdateError("Wait for the FiberHMM installation to finish.")
        # Marked before the helper launches, the job's lock released while it runs (it may take minutes): a second
        # Restart answers "restarting", and status polls and installs never wait on it.
        before = dict(_job)
        _job.update(state="restarting")
    try:
        launch_restart()
    except Exception as error:
        with _lock:
            _job.clear()
            _job.update(before)
        raise UpdateError(str(error)) from error
    with _lock:
        return dict(_job)


def reset() -> None:
    global _last, _last_at, _offer
    _last, _last_at, _offer = None, 0.0, None
    _INSTALLED_THIS_PROCESS.clear()   # a fresh process (tests' restart)
    _job.clear()
    _job.update(state="idle")
