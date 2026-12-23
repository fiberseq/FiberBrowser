"""Resolve the FiberHMM inference package used by FiberBrowser.

Which FiberHMM a process runs (``fiberhmm_selection``):

- **Packaged apps** (the Mac app, the Windows app's WSL distribution; services/app_build.py) run the FiberHMM
  bundled with them. ``FIBERHMM_SOURCE_DIR`` > the app's own choice (Settings > FiberHMM: bundled or a custom
  source tree or verified update, ``~/.fiberhmm/app_settings.json``) > bundled. ``fiberhmm_source_dir`` in
  ``~/.fiberhmm/browser_settings.json`` does not apply to them.
- **Source runs and pip installs** (``python browser.py``, ``fiberbrowser``): ``FIBERHMM_SOURCE_DIR`` >
  ``fiberhmm_source_dir`` in ``~/.fiberhmm/browser_settings.json`` > the ``fiberhmm`` installed in their Python
  (``pip install "fiberhmm[consensus]>=3.2.2,<4"``).

A source tree is put first on ``sys.path`` so an older installed package never shadows it.

Each build declares the FiberHMM features it needs: core needs FiberHMM 3.0 (``CORE_REQUIREMENTS``), a plugin
pack adds its own (``"fiberhmm"`` in its ``fiberbrowser-pack.json``). The selected FiberHMM is checked from its
files, without importing it into the server (a package imported and then swapped is never safe). A packaged app whose custom
FiberHMM lacks a feature falls back to its bundled one, with a one-line notice; a source run keeps the tree it was
pointed at and says what won't work. Nothing runs silently without the features. ``log_fiberhmm_runtime`` prints
the choice and its notices at startup.
"""
from __future__ import annotations

import importlib
import importlib.machinery
import json
import os
import re
import sys
import subprocess
import warnings
from pathlib import Path
from typing import Iterable, Optional


_CONFIGURED_ROOT: Optional[str] = None
# The app's own choice (Settings), read once per process: changing it takes effect at the next start.
_APP_CHOICE: Optional[tuple] = None
_OVERLAY_CHECKS: dict[tuple, Optional[str]] = {}
_WARNED_STALE_FALLBACKS: set[tuple[str, str]] = set()
ACTIVE_CHOICE_ENV = "FIBERBROWSER_ACTIVE_FIBERHMM"


MIN_FIBERHMM_MAJOR = 3
# FiberHMM 3.2.0 is the first release with fiberhmm.scan, fiberhmm.nuc, fiberhmm.assoc, fiberhmm.io.scan_ma and
# fiberhmm.io.graph_lift; 3.2.2 is the first whose scans read MA groups first, as FiberBrowser 3.1.1's read rows do
# (so scans and the read panel agree). The feature checks below still refuse a FiberHMM without the modules.
FIBERHMM_REQUIREMENT = "fiberhmm[consensus]>=3.2.2,<4"
# The supported range as versions, derived from the requirement above (compatibility checks and messages).
MIN_FIBERHMM_VERSION = re.search(r">=\s*([0-9][0-9.]*)", FIBERHMM_REQUIREMENT).group(1)
MAX_FIBERHMM_MAJOR = int(re.search(r"<\s*([0-9]+)", FIBERHMM_REQUIREMENT).group(1))
# The FiberHMM releases this FiberBrowser was tested with end below this version (exclusive). The in-app updater
# offers and loads only FiberHMM overlays below it, and a FiberHMM at or above it gets a startup note. The install pin
# above stays wider (<4) so pip users can take a later FiberHMM 3.x alongside; packaged builds freeze this value in
# their build info (packaging/write_build_info.py, "fiberhmm_tested_below").
FIBERHMM_TESTED_BELOW = "3.4"
# What every build needs. Plugin packs add theirs in their manifest (plugins/packs.py, ARCHITECTURE.md):
#   "fiberhmm": {"features": [{"label": "...", "module": "fiberhmm.x.y",
#                              "names": ["function", ...],                       (optional: defined in that module)
#                              "schema": {"module": "fiberhmm.x.y.z", "name": "SCHEMA", "min": "prefix.v1"}}],
#                "min_version": "3.0"}                                             (optional)
CORE_REQUIREMENTS = {
    "min_version": "3.2.2",
    "features": [
        {"label": "FiberHMM 3.0 core (footprint classes)", "module": "fiberhmm.inference.consensus.workflow"},
        {"label": "FiberHMM 3.0 core (strand rescue)", "module": "fiberhmm.inference.strand_rescue"},
        # Scans, the feature hub, the nucleosome panel, co-occurrence and graph mode / live lift import these
        # FiberHMM modules (first released after FiberHMM 3.1.0). Each entry names functions FiberBrowser
        # imports from that module; no entry's module is a parent package of another's.
        {"label": "fiberhmm.scan (scans and the feature hub)", "module": "fiberhmm.scan.runner",
         "names": ["resolve_modules", "base_key"]},
        {"label": "fiberhmm.scan (scan reads)", "module": "fiberhmm.scan.reads",
         "names": ["iter_records", "resolve_read_policy", "passes", "record_ref"]},
        {"label": "fiberhmm.scan (scan directories)", "module": "fiberhmm.scan.reader", "names": ["ScanDir"]},
        {"label": "fiberhmm.scan (scan units)", "module": "fiberhmm.scan.units", "names": ["plan"]},
        {"label": "fiberhmm.nuc (nucleosome records)", "module": "fiberhmm.nuc.records",
         "names": ["decode_record", "DecodeContext"]},
        {"label": "fiberhmm.nuc (nucleosome regularity)", "module": "fiberhmm.nuc.regularity",
         "names": ["decode_score", "sliding_regularity", "tile_reference", "RegularityParams"]},
        {"label": "fiberhmm.nuc (nucleosome BAM groups)", "module": "fiberhmm.nuc.tags",
         "names": ["read_nuc_groups", "encode_nucmol"]},
        {"label": "fiberhmm.assoc (co-occurrence)", "module": "fiberhmm.assoc.cooccur",
         "names": ["cooccurrence", "MoleculeTable", "FeatureStates"]},
        {"label": "fiberhmm.assoc (association statistics)", "module": "fiberhmm.assoc.nucleosome",
         "names": ["condition_stats", "random_backgrounds"]},
        {"label": "fiberhmm.io.scan_ma (scan BAM group contracts)", "module": "fiberhmm.io.scan_ma",
         "names": ["scan_contracts"]},
        {"label": "fiberhmm.io.graph_lift (graph mode and live lift)", "module": "fiberhmm.io.graph_lift",
         "names": ["lift_pg_record", "repair_record", "header_lift_state", "RepairStats"]},
    ],
}
BROWSER_DIR = Path(__file__).resolve().parent.parent


def _valid_source_tree(path: str) -> Optional[Path]:
    """The folder when it holds a FiberHMM package (``fiberhmm/``), else None. What the package lacks is the
    capability check's business (a source run keeps such a tree; a packaged app falls back)."""
    resolved = Path(path).expanduser().resolve()
    pkg = resolved / "fiberhmm"
    if (pkg / "__init__.py").is_file() or (pkg / "inference" / "strand_rescue.py").is_file():
        return resolved
    return None


def _version_key(text: str) -> tuple:
    parts = []
    for chunk in str(text or "").lstrip("vV").split("."):
        digits = re.match(r"\d+", chunk)
        if not digits:
            break
        parts.append(int(digits.group()))
    return tuple(parts)


def required_features() -> list[dict]:
    """Core's requirements plus those of this build's plugin packs (read from their manifests, never imported)."""
    out = [dict(CORE_REQUIREMENTS)]
    try:
        manifests = sorted(BROWSER_DIR.glob("*/fiberbrowser-pack.json"))
    except OSError:
        manifests = []
    for manifest in manifests:
        try:
            data = json.loads(manifest.read_text())
        except (OSError, ValueError):
            continue
        req = data.get("fiberhmm") if isinstance(data, dict) else None
        if isinstance(req, dict):
            out.append({**req, "pack": data.get("label") or data.get("name")})
    return out


def _module_file(package_dir: Path, module: str) -> Optional[Path]:
    base = package_dir.parent
    stem = base.joinpath(*module.split("."))
    for candidate in (stem.with_suffix(".py"), stem / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def package_version(package_dir: Optional[Path]) -> Optional[str]:
    """``__version__`` of a FiberHMM package folder, read from its files."""
    if package_dir is None:
        return None
    for name in ("__init__.py", "_version.py", "version.py"):
        match = re.search(r"^__version__\s*=\s*['\"]([^'\"]+)['\"]", _read(package_dir / name), re.M)
        if match:
            return match.group(1)
    return None


def _schema_ok(found: str, minimum: str) -> bool:
    lead = re.match(r"(.*?)(\d+)$", minimum)
    have = re.match(r"(.*?)(\d+)$", found or "")
    if not lead or not have:
        return found == minimum
    return have.group(1) == lead.group(1) and int(have.group(2)) >= int(lead.group(2))


def missing_features(package_dir: Optional[Path], requirements: Optional[list] = None) -> list[str]:
    """The labels of the required features a FiberHMM package folder lacks (checked from its files)."""
    if package_dir is None or not (package_dir / "__init__.py").is_file():
        return ["FiberHMM itself"]
    missing: list[str] = []
    version = package_version(package_dir)
    for req in requirements if requirements is not None else required_features():
        minimum = req.get("min_version")
        if minimum and version and _version_key(version) < _version_key(minimum):
            label = f"FiberHMM {minimum} or newer"
            if label not in missing:
                missing.append(label)
        for feature in req.get("features") or []:
            label = str(feature.get("label") or feature.get("module"))
            path = _module_file(package_dir, str(feature.get("module") or ""))
            ok = path is not None
            if ok and feature.get("names"):
                text = _read(path)
                ok = all(re.search(rf"^(def|class)\s+{re.escape(n)}\b|^{re.escape(n)}\s*=", text, re.M)
                         for n in feature["names"])
            schema = feature.get("schema")
            if ok and isinstance(schema, dict):
                schema_file = _module_file(package_dir, str(schema.get("module") or feature.get("module")))
                name = re.escape(str(schema.get("name") or "SCHEMA"))
                match = re.search(rf"^{name}\s*=\s*['\"]([^'\"]+)['\"]", _read(schema_file) if schema_file else "", re.M)
                ok = bool(match) and _schema_ok(match.group(1), str(schema.get("min") or ""))
            if not ok and label not in missing:
                missing.append(label)
    return missing


_SCAN_PEAKS_FEATURES = [
    {"label": "fiberhmm.scan (peak scanning runner)", "module": "fiberhmm.scan.runner", "names": ["run_units"]},
    {"label": "fiberhmm.scan (peak scanning types)", "module": "fiberhmm.scan.types", "names": ["ScanUnit", "UnitResult"]},
    {"label": "fiberhmm.scan (peak scanning module)", "module": "fiberhmm.scan.modules.peaks", "names": ["PeaksModule"]},
    {"label": "fiberhmm.scan (peak scanning core)", "module": "fiberhmm.scan.peaks_core",
     "names": ["build_peak_thresholds", "scan_signal_from_counts", "smooth_scan_signal"]},
]


def _missing_scan_features(package_dir: Optional[Path], requirements: list[dict]) -> list[str]:
    """Required ``fiberhmm.scan`` features (including the full scan:peaks contract) that ``package_dir`` lacks."""
    scan_reqs = [
        {"features": [f for f in (req.get("features") or [])
                      if str(f.get("module") or "").startswith("fiberhmm.scan")]}
        for req in requirements
    ]
    scan_reqs = [r for r in scan_reqs if r["features"]]
    scan_reqs.append({"features": _SCAN_PEAKS_FEATURES})
    return missing_features(package_dir, scan_reqs)


def default_package_dir(exclude: Iterable[str] = ()) -> Optional[Path]:
    """The FiberHMM package this Python has without a source tree: the bundled one in a packaged app, the
    installed one elsewhere. Found without importing it (and never inside ``exclude``d source trees)."""
    skip = {str(Path(p).expanduser().resolve()) for p in exclude if p}
    if _CONFIGURED_ROOT:
        skip.add(str(Path(_CONFIGURED_ROOT).expanduser().resolve()))
    from services import app_settings
    overlays = (app_settings.settings_path().parent / "fiberhmm").resolve()
    search = [p for p in sys.path if str(Path(p or ".").resolve()) not in skip
              and not Path(p or ".").resolve().is_relative_to(overlays)]
    try:
        spec = importlib.machinery.PathFinder.find_spec("fiberhmm", search)
    except (ImportError, ValueError):
        spec = None
    if spec is not None and spec.origin and os.path.isfile(spec.origin):
        return Path(spec.origin).resolve().parent
    if spec is not None and spec.submodule_search_locations:
        return Path(list(spec.submodule_search_locations)[0]).resolve()
    return None


def _default_version(package_dir: Optional[Path]) -> Optional[str]:
    try:
        from importlib.metadata import distributions
        if package_dir is not None and getattr(sys, "frozen", False):
            # An active overlay has its own dist-info first on sys.path. Only
            # metadata beside the bundled package describes the bundled version.
            for distribution in distributions(path=[str(package_dir.parent)]):
                if distribution.metadata.get("Name", "").lower() == "fiberhmm":
                    return distribution.version
    except Exception:
        pass
    return package_version(package_dir)


def _app_choice() -> tuple:
    global _APP_CHOICE
    if _APP_CHOICE is None:
        inherited = os.environ.get(ACTIVE_CHOICE_ENV)
        if inherited:
            choice = json.loads(inherited)
            if (not isinstance(choice, list) or len(choice) != 3 or
                    choice[0] not in ("bundled", "custom", "updated") or
                    not all(isinstance(part, str) for part in choice)):
                raise ValueError("Invalid active FiberHMM worker selection")
            _APP_CHOICE = tuple(choice)
            return _APP_CHOICE  # workers never read pending settings or prune
        from services import app_settings
        choice = app_settings.load()["fiberhmm"]
        _APP_CHOICE = (str(choice.get("source") or "bundled"), str(choice.get("custom_path") or ""),
                       str(choice.get("overlay_version") or ""))
        # Finish cleanup deferred while the previous process still used an old
        # overlay. This is once per packaged process, before its imports/jobs.
        from services.fiberhmm_update import prune
        prune()
    return _APP_CHOICE


def worker_environment() -> dict[str, str]:
    """Pass the server's active runtime across the frozen worker boundary.

    Use the resolved selection, including any bundled fallback. A newly saved
    choice belongs to the next server, never to a job in this one.
    """
    from services.app_build import is_packaged
    if not is_packaged():
        return {}
    selected = fiberhmm_selection()
    if selected['source'] == 'updated':
        choice = ('updated', '', _app_choice()[2])
    elif selected['source'] == 'app':
        choice = ('custom', selected['root'], '')
    else:
        choice = ('bundled', '', '')
    return {ACTIVE_CHOICE_ENV: json.dumps(choice)}


def _join(labels: list) -> str:
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


_SOURCE_NAMES = {"env": "FIBERHMM_SOURCE_DIR", "app": "the app's Settings", "settings": "browser_settings.json",
                 "updated": "updated FiberHMM", "bundled": "bundled with the app", "installed": "installed in this Python"}


def fiberhmm_selection() -> dict:
    """Which FiberHMM this process runs, why, and what it lacks (see the module's docstring).

    ``source``: ``env`` | ``app`` | ``settings`` (a source tree), ``updated`` (an overlay), or ``bundled`` | ``installed``; ``root``: the
    source tree put on ``sys.path`` (None: the bundled / installed package); ``notices``: one-line messages for
    the person (a fallback, missing features).
    """
    from services.app_build import is_packaged
    from services.user_settings import settings_file_fiberhmm_source_dir
    packaged = is_packaged()
    default_kind = "bundled" if packaged else "installed"
    overlay_reason = "invalid overlay setting"
    superseded = False   # the stored overlay is no newer than the bundled FiberHMM (an app update bundles a newer one)
    env = os.environ.get("FIBERHMM_SOURCE_DIR") or ""
    if env:
        requested = ("env", env)
    elif packaged:
        source, custom, overlay = _app_choice()
        requested = ("app", custom) if source == "custom" and custom else ("bundled", "")
        if source == "updated" and overlay:
            from services.fiberhmm_update import overlay_site, supported, unsupported_reason
            try:
                requested = ("updated", str(overlay_site(overlay)))
            except ValueError:
                requested = ("updated", "")
                if not supported(overlay):
                    overlay_reason = unsupported_reason(overlay)
                    # Only when that is the reason (an overlay below the minimum keeps its own notice).
                    superseded = overlay_reason.startswith("the bundled FiberHMM ")
    else:
        from_file = settings_file_fiberhmm_source_dir()
        requested = ("settings", from_file) if from_file else ("installed", "")
    kind, raw = requested
    notices: list[str] = []
    root: Optional[Path] = None
    requirements = required_features()
    default_dir = default_package_dir(exclude=(raw,) if raw else ())
    default_version = _default_version(default_dir)
    default_label = f"the {default_kind} FiberHMM" + (f" {default_version}" if default_version else "")
    if kind == "updated":
        overlay = _app_choice()[2]
        key = (raw, overlay, str(BROWSER_DIR))
        if key not in _OVERLAY_CHECKS:
            _OVERLAY_CHECKS[key] = check_overlay(Path(raw), overlay) if raw else overlay_reason
        error = _OVERLAY_CHECKS[key]
        if error:
            if superseded:
                from packaging.version import Version
                relation = "the same version as" if Version(overlay) == Version(default_version) else "newer than"
                notices.append(f"Using {default_label} ({relation} the installed update {overlay}).")
            else:
                notices.append(f"Updated FiberHMM {overlay} could not load ({error}); using {default_label}.")
            raw, kind = "", default_kind
    if raw:
        root = _valid_source_tree(raw)
        if root is None:
            notices.append(f"Custom FiberHMM at {raw} ({_SOURCE_NAMES[kind]}) is not a FiberHMM source tree; "
                           f"using {default_label}.")
            kind = default_kind
    package_dir = (root / "fiberhmm") if root is not None else default_dir
    missing = missing_features(package_dir, requirements)
    if root is not None and missing and packaged:
        notices.append(f"Custom FiberHMM at {root} lacks {_join(missing)}; using {default_label}.")
        root, kind, package_dir = None, default_kind, default_dir
        missing = missing_features(package_dir, requirements)
    elif root is not None and not packaged and kind == "settings":
        # A stale fiberhmm_source_dir in browser_settings.json (e.g. FiberHMM 3.0 without fiberhmm.scan)
        # must not shadow a working installed/bundled FiberHMM and break scan_peaks.
        scan_missing = _missing_scan_features(package_dir, requirements)
        if scan_missing and default_dir is not None and not _missing_scan_features(default_dir, requirements):
            notices.append(
                f"WARNING: Stale fiberhmm_source_dir at {root} ({_SOURCE_NAMES[kind]}) lacks "
                f"{_join(scan_missing)}; falling back to {default_label}."
            )
            root, kind, package_dir = None, default_kind, default_dir
            missing = missing_features(package_dir, requirements)
    version = package_version(package_dir) if root is not None else default_version
    if missing and package_dir is not None and "FiberHMM itself" not in missing:
        where = "Custom FiberHMM" if root is not None else f"The {kind} FiberHMM"
        notices.append(f"{where}{' ' + version if version else ''} at {package_dir.parent if root is not None else package_dir} "
                       f"lacks {_join(missing)}; what needs it won't work.")
    choice = None
    if packaged:
        from services import app_settings
        if os.environ.get(ACTIVE_CHOICE_ENV):
            source, custom, overlay = _app_choice()
            stored = {'source': source, 'custom_path': custom, 'overlay_version': overlay}
        else:
            stored = app_settings.load()["fiberhmm"]
        choice = {"source": stored.get("source"), "custom_path": stored.get("custom_path") or "",
                  "overlay_version": stored.get("overlay_version") or "",
                  "restart_needed": (str(stored.get("source")), str(stored.get("custom_path") or ""),
                                     str(stored.get("overlay_version") or "")) != _app_choice()
                  or _installed_since_start(stored)}
    return {
        "packaged": packaged,
        "requested": {"source": requested[0], "path": requested[1] or None},
        "source": kind,
        "source_label": _SOURCE_NAMES[kind],
        "root": str(root) if root is not None else None,
        "package_dir": str(package_dir) if package_dir is not None else None,
        "version": version,
        "bundled": {"path": str(default_dir) if default_dir else None, "version": default_version, "kind": default_kind},
        "requirements": [f.get("label") for r in requirements for f in r.get("features") or []],
        "missing": missing,
        "notices": notices,
        "app_choice": choice,
    }


def bundled_fiberhmm_root() -> Optional[Path]:
    """The FiberHMM source tree this process puts first on ``sys.path``, or None for the bundled / installed
    package (``fiberhmm_selection``; the name predates packaged apps: it is the *selected* source tree)."""
    root = fiberhmm_selection()["root"]
    return Path(root) if root else None


def fiberhmm_install_help(source: Optional[str] = None) -> str:
    """How to install a compatible FiberHMM into the Browser's own Python."""
    import shlex
    python = shlex.quote(sys.executable)
    command = f"{python} -m pip install --upgrade {shlex.quote(FIBERHMM_REQUIREMENT)}"
    text = (
        f"Install a compatible FiberHMM (>={MIN_FIBERHMM_VERSION},<{MAX_FIBERHMM_MAJOR}) with its consensus dependencies in the same Python "
        f"environment as FiberBrowser, then restart the Browser. Command: {command}."
    )
    if source:
        text += (
            f" For the FiberHMM source tree this Browser is configured to use: "
            f"{python} -m pip install --upgrade {shlex.quote(str(source) + '[consensus]')}."
        )
    return text


def _release(version: str) -> Optional[tuple]:
    """The numeric release of ``version`` (3.2.0 for "3.2.0.dev1+g..."), padded to three parts; None if unparsable."""
    # A whole PEP 440 version without an epoch (audit 63 B-L1): "3.3garbage" and "1!3.2.2" are unparsable.
    match = re.fullmatch(r"\s*v?([0-9]+(?:\.[0-9]+)*)(?:[-_.]?(?:a|b|rc|alpha|beta|c|pre|preview)[-_.]?[0-9]*)?"
                         r"(?:(?:-[0-9]+)|(?:[-_.]?(?:post|rev|r)[-_.]?[0-9]*))?(?:[-_.]?dev[-_.]?[0-9]*)?"
                         r"(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?\s*", str(version or ""), re.I)
    if not match:
        return None
    parts = tuple(int(p) for p in match.group(1).split("."))
    return parts + (0,) * (3 - len(parts))


def fiberhmm_version_supported(version: str) -> bool:
    """Is ``version`` inside FIBERHMM_REQUIREMENT's range (>= MIN_FIBERHMM_VERSION, < MAX_FIBERHMM_MAJOR)?"""
    release = _release(version)
    if release is None or not (_release(MIN_FIBERHMM_VERSION) <= release and release[0] < MAX_FIBERHMM_MAJOR):
        return False
    try:   # a pre- or dev-release of the floor release sorts below the floor (PEP 440; Codex r3 L2)
        from packaging.version import Version
        return Version(version.strip().lstrip("v")) >= Version(MIN_FIBERHMM_VERSION)
    except Exception:
        return True


def fiberhmm_version_tested(version: str) -> bool:
    """Is ``version`` below the version this FiberBrowser was tested up to (FIBERHMM_TESTED_BELOW, or a packaged
    build's frozen value)?"""
    release = _release(version)
    try:
        from services.fiberhmm_update import tested_below
        bound = tested_below()
    except Exception:
        bound = FIBERHMM_TESTED_BELOW
    return release is not None and release < _release(bound)


def describe_fiberhmm() -> dict:
    """Which FiberHMM this process imports: version, location, compatibility."""
    configure_fiberhmm_runtime()
    try:
        import fiberhmm
    except Exception as error:  # ImportError, or a broken install
        return {"available": False, "version": None, "path": None, "compatible": False,
                "error": f"{type(error).__name__}: {error}"}
    version = str(getattr(fiberhmm, "__version__", "") or "unknown")
    path = str(Path(getattr(fiberhmm, "__file__", "") or "").parent) or None
    return {"available": True, "version": version, "path": path,
            "compatible": fiberhmm_version_supported(version), "tested": fiberhmm_version_tested(version),
            "error": None}


def fiberhmm_version() -> Optional[str]:
    """The imported FiberHMM's version string, or None when it isn't installed."""
    info = describe_fiberhmm()
    return info["version"] if info["available"] else None


def log_fiberhmm_runtime(printer=print) -> dict:
    """Print the FiberHMM version and location; warn when missing or too old."""
    info = describe_fiberhmm()
    if not info["available"]:
        printer(f"  FiberHMM: not installed ({info['error']}). Browsing works; footprint classes, "
                f"chemistry detection and BAM export need it. {fiberhmm_install_help()}")
    elif not info["compatible"]:
        printer(f"  WARNING: FiberHMM {info['version']} at {info['path']} is outside the supported range "
                f"(>={MIN_FIBERHMM_VERSION},<{MAX_FIBERHMM_MAJOR}); footprint classes may fail or disagree with this Browser. "
                f"{fiberhmm_install_help()}")
    else:
        printer(f"  FiberHMM: {info['version']} ({info['path']})")
        if not info.get("tested", True):
            from services.fiberhmm_update import tested_below
            printer(f"  NOTE: FiberHMM {info['version']} is newer than this FiberBrowser was tested with "
                    f"(below {tested_below()}); update FiberBrowser if something disagrees.")
    try:
        selection = fiberhmm_selection()
    except Exception as error:  # never stop the server over the report
        printer(f"  WARNING: could not check which FiberHMM to use: {error}")
        return info
    req_info = selection.get("requested") or {}
    stale_raw = req_info.get("path") or ""
    stale_key = (
        str(Path(stale_raw).expanduser().resolve()) if stale_raw else "",
        str(selection.get("package_dir") or ""),
    )
    for notice in selection["notices"]:
        if (printer is print and notice.startswith("WARNING: Stale fiberhmm_source_dir")
                and stale_key in _WARNED_STALE_FALLBACKS):
            continue
        if notice.startswith("WARNING: Stale fiberhmm_source_dir") and printer is print:
            _WARNED_STALE_FALLBACKS.add(stale_key)
        prefix = "" if notice.startswith("WARNING:") else "NOTE: "
        printer(f"  {prefix}{notice}")
    info = {**info, "selection": selection}
    return info


def _installed_since_start(stored: dict) -> bool:
    """Whether the selected overlay was installed or repaired by this process (audit 63 B-M13): it needs a restart even
    when the saved choice equals the one the process started with (a damaged overlay repaired in place)."""
    try:
        from services.fiberhmm_update import _INSTALLED_THIS_PROCESS
    except Exception:
        return False
    overlay = stored.get("overlay_version")
    return stored.get("source") == "updated" and isinstance(overlay, str) and overlay in _INSTALLED_THIS_PROCESS


def configure_fiberhmm_runtime(*, strict: bool = False) -> Optional[str]:
    """Prefer paired source; inference may require a non-shadowed runtime.

    Basic browsing can still start when an embedding process loaded a different
    package first. Inference must request ``strict=True`` and fail with a restart
    instruction rather than silently use that older package. Never hot-swap a
    partly imported Python package.
    """
    global _CONFIGURED_ROOT
    root = bundled_fiberhmm_root()
    if root is None:
        from services.app_build import is_packaged
        if is_packaged():
            from services import app_settings
            overlays = (app_settings.settings_path().parent / "fiberhmm").resolve()
            # PYTHONPATH/cwd may already contain a failed overlay in a child.
            # Falling back must remove that search path before the first import.
            sys.path[:] = [p for p in sys.path if not Path(p or ".").resolve().is_relative_to(overlays)]
            if _CONFIGURED_ROOT and Path(_CONFIGURED_ROOT).is_relative_to(overlays):
                _CONFIGURED_ROOT = None
            importlib.invalidate_caches()
            # A superseded overlay imported before this call is still the loaded package (audit 63 B-M13): strict
            # callers (inference) refuse it rather than run it.
            loaded = sys.modules.get("fiberhmm")
            loaded_file = getattr(loaded, "__file__", None) if loaded else None
            if strict and loaded_file and Path(loaded_file).resolve().is_relative_to(overlays):
                raise ValueError(
                    f"FiberHMM runtime mismatch: loaded {str(Path(loaded_file).resolve())!r} from an overlay this app "
                    "no longer uses. Restart FiberBrowser to load the bundled FiberHMM.")
        else:
            sel = fiberhmm_selection()
            req_info = sel.get("requested") or {}
            if req_info.get("source") == "settings" and sel.get("source") != "settings":
                stale_raw = req_info.get("path") or ""
                stale_resolved = str(Path(stale_raw).expanduser().resolve()) if stale_raw else ""
                # Only remove confirmed rejected FiberHMM source roots (or a root this runtime installed);
                # never strip unrelated sys.path entries such as '.' when a setting points at a non-tree dir.
                is_rejected_tree = bool(stale_raw and _valid_source_tree(stale_raw) is not None)
                was_configured = bool(
                    stale_resolved and _CONFIGURED_ROOT
                    and str(Path(_CONFIGURED_ROOT).expanduser().resolve()) == stale_resolved
                )
                if stale_resolved and (is_rejected_tree or was_configured):
                    if was_configured:
                        _CONFIGURED_ROOT = None
                    sys.path[:] = [p for p in sys.path if str(Path(p or ".").expanduser().resolve()) != stale_resolved]
                    importlib.invalidate_caches()
                for notice in sel.get("notices") or ():
                    if notice.startswith("WARNING:"):
                        warn_key = (stale_resolved, str(sel.get("package_dir") or ""))
                        if warn_key not in _WARNED_STALE_FALLBACKS:
                            _WARNED_STALE_FALLBACKS.add(warn_key)
                            warnings.warn(notice, RuntimeWarning, stacklevel=2)
                loaded = sys.modules.get("fiberhmm")
                loaded_file = getattr(loaded, "__file__", None) if loaded else None
                expected_pkg_raw = sel.get("package_dir")
                if strict and loaded_file and expected_pkg_raw:
                    loaded_parent = Path(loaded_file).expanduser().resolve().parent
                    expected_pkg = Path(expected_pkg_raw).expanduser().resolve()
                    same_pkg = loaded_parent == expected_pkg
                    if not same_pkg:
                        try:
                            same_pkg = loaded_parent.samefile(expected_pkg)
                        except OSError:
                            same_pkg = False
                    if not same_pkg:
                        raise ValueError(
                            f"FiberHMM runtime mismatch: loaded {str(Path(loaded_file).resolve())!r}, "
                            f"expected installed package {str(expected_pkg)!r} after falling back from stale "
                            "browser_settings.json fiberhmm_source_dir. Restart FiberBrowser so the installed "
                            "FiberHMM is imported cleanly."
                        )
        return _CONFIGURED_ROOT
    root_text = str(root)

    loaded = sys.modules.get("fiberhmm")
    loaded_path = Path(getattr(loaded, "__file__", "")).resolve() if loaded else None
    package_matches = loaded_path is None or loaded_path.parent == root / 'fiberhmm'
    if loaded_path and not package_matches:
        try:
            # Mounted case-insensitive filesystems can expose the same source
            # through differently cased paths. Compare directory identity, not
            # just the __init__ file (which might itself be a copied hardlink).
            package_matches = loaded_path.parent.samefile(root / 'fiberhmm')
        except OSError:
            pass
    if loaded_path and not package_matches:
        if strict:
            raise ValueError(
                f"FiberHMM runtime mismatch: loaded {str(loaded_path)!r}, expected source {root_text!r}. "
                "Restart FiberBrowser with FIBERHMM_SOURCE_DIR set before importing FiberHMM; "
                "do not mix an older installed or shadow package with the current caller."
            )
        return None

    sys.path[:] = [value for value in sys.path if str(Path(value or ".").resolve()) != root_text]
    sys.path.insert(0, root_text)
    importlib.invalidate_caches()
    _CONFIGURED_ROOT = root_text
    return _CONFIGURED_ROOT



def check_overlay(site: Path, expected_version: str) -> Optional[str]:
    """Check the existing feature contract and import in a disposable process.

    No FiberHMM modules are loaded into the server before runtime selection.
    The explicit path insertion is also necessary for the frozen interpreter.
    """
    code = """
import sys, json, importlib
from pathlib import Path
site, backend, version, requirements = json.loads(sys.argv[1])
sys.path[:0] = [site, backend]
from services.fiberhmm_runtime import missing_features
missing = missing_features(Path(site) / 'fiberhmm', requirements)
if missing:
    raise RuntimeError(', '.join(missing))
import fiberhmm
if Path(fiberhmm.__file__).resolve().parent != (Path(site) / 'fiberhmm').resolve():
    raise RuntimeError('the overlay import was shadowed')
if str(getattr(fiberhmm, '__version__', '')) != version:
    raise RuntimeError('overlay version does not match its release')
for requirement in requirements:
    for feature in requirement.get('features') or []:
        module = importlib.import_module(feature['module'])
        for name in feature.get('names') or []:
            getattr(module, name)
        schema = feature.get('schema')
        if schema:
            schema_module = importlib.import_module(schema.get('module') or feature['module'])
            getattr(schema_module, schema.get('name') or 'SCHEMA')
print(version)
"""
    try:
        result = subprocess.run([sys.executable, "-c", code,
                                 json.dumps([str(site.resolve()), str(BROWSER_DIR), expected_version, required_features()])],
                                cwd=str(site) if site.is_dir() else str(BROWSER_DIR),
                                capture_output=True, text=True, timeout=60)
        if result.returncode:
            return (result.stderr or result.stdout or "import failed").strip()[-1200:]
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    return None
