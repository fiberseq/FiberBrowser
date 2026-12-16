#!/usr/bin/env python3
"""Write a packaged build's information file (browser/services/app_build.py reads it at run time).

    python3 packaging/write_build_info.py --out FiberBrowser.app/Contents/Resources/fiberbrowser-build.json \
        --flavor public --version 3.0.0 --platform macos-arm64 --fiberhmm-version 3.0.0 [--commit abc1234]

Its presence makes FiberBrowser a packaged app: it runs its bundled FiberHMM by default and offers app updates
from its channel (the flavour). Optional settings from the environment:

    FB_BUILD_NUMBER   the build (default: the source commit's UTC time, YYYYMMDD.HHMM, so the Mac app and the WSL
                      distribution built from one commit share it and an update manifest compares them right; the
                      UTC time now when there is no commit). A lab rebuild of the same version is newer when its
                      build is.

The commit: --commit, else the source commit an exported (public) tree records in packaging/source.json
(legacy source archives record it there), else none.
    FB_UPDATE_URL     an update manifest address baked into the build (https://, file:// or a path); default none
    FB_UPDATE_REPO    the GitHub repository (owner/name) of the channel's releases, instead of the flavour's default
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

SCHEMA = "fiberbrowser.build.v1"
HERE = Path(__file__).resolve().parent
# Legacy source archives may record their original commit and its time here.
SOURCE_FILE = HERE / "source.json"


def source_record(path: Path = SOURCE_FILE) -> dict:
    """The exported tree's source commit ({} in a git checkout of the source)."""
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def commit_time(root: Path = HERE.parent) -> int | None:
    """The checkout's HEAD commit time (Unix seconds), None outside a git checkout."""
    try:
        out = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%ct"], capture_output=True, text=True, timeout=10)
        return int(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def default_build_number(source: dict | None = None, root: Path = HERE.parent) -> str:
    """The source commit's UTC time (shared by every build of that commit), else the time now."""
    record = source_record() if source is None else source
    when = record.get("committed_at") if isinstance(record.get("committed_at"), (int, float)) else commit_time(root)
    return time.strftime("%Y%m%d.%H%M", time.gmtime(when if when is not None else time.time()))


def fiberhmm_minimum(root: Path) -> str:
    """Freeze this source build's supported FiberHMM floor into its build info."""
    try:
        match = re.search(r'fiberhmm\[consensus\]>=([0-9.]+),<4', (root / "pyproject.toml").read_text())
        if match:
            return match.group(1)
    except OSError:
        pass
    return ""  # unknown: the app then uses services/fiberhmm_runtime.FIBERHMM_REQUIREMENT's floor


def fiberhmm_tested_below(root: Path) -> str:
    """Freeze the first FiberHMM version this source was not tested with (fiberhmm_runtime.FIBERHMM_TESTED_BELOW):
    the app's FiberHMM updater offers and loads only releases below it."""
    try:
        text = (root / "browser" / "services" / "fiberhmm_runtime.py").read_text()
        match = re.search(r'^FIBERHMM_TESTED_BELOW\s*=\s*["\']([0-9][0-9.]*)["\']', text, re.M)
        if match:
            return match.group(1)
    except OSError:
        pass
    return ""  # unknown: the app then uses services/fiberhmm_runtime.FIBERHMM_TESTED_BELOW


# A whole PEP 440 public version without an epoch (audit 63 B-L1): release, pre, post, dev and a local label; anything
# else ("3.3garbage", "1!3.2.2") is unreadable and refused.
_VERSION_RE = re.compile(r"\s*v?(\d+(?:\.\d+)*)(?:[-_.]?(?:a|b|rc|alpha|beta|c|pre|preview)[-_.]?\d*)?"
                         r"(?:(?:-\d+)|(?:[-_.]?(?:post|rev|r)[-_.]?\d*))?(?:[-_.]?dev[-_.]?\d*)?(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?\s*",
                         re.I)


def _release(version: str) -> tuple[int, ...] | None:
    """A version's release numbers (3.2.2 -> (3, 2, 2); a pre-release counts as its release); None if unreadable
    (not a whole PEP 440 version without an epoch)."""
    match = _VERSION_RE.fullmatch(version or "")
    return tuple(int(x) for x in match.group(1).split(".")) if match else None


def fiberhmm_floor(root: Path) -> str:
    """The lowest FiberHMM this source supports (fiberhmm_runtime.FIBERHMM_REQUIREMENT's >= bound)."""
    try:
        text = (root / "browser" / "services" / "fiberhmm_runtime.py").read_text()
        match = re.search(r'^FIBERHMM_REQUIREMENT\s*=\s*["\'][^"\']*>=\s*([0-9][0-9.]*)', text, re.M)
        if match:
            return match.group(1)
    except OSError:
        pass
    return ""


def _at_least(a: tuple[int, ...], b: tuple[int, ...]) -> bool:
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) >= b + (0,) * (width - len(b))


def fiberhmm_range_problem(version: str, root: Path) -> str:
    """Why a build must not bundle this FiberHMM ('' when it may): a release at or above this source's
    FIBERHMM_TESTED_BELOW was never tested with it, whatever the build's pip requirement resolves to."""
    got = _release(version)
    if got is None:
        return f"cannot read the bundled FiberHMM version {version!r}"
    floor = fiberhmm_floor(root)
    # A pre- or dev-release of the floor release sorts below it (PEP 440; Codex r3 L2): 3.2.2rc1 < 3.2.2.
    pre = bool(re.search(r"(?:a|b|rc|alpha|beta|c|pre|preview|dev)[-_.]?\d*", (version or "").lower().split("+")[0]
                         .split(".".join(map(str, got)), 1)[-1])) if got else False
    floor_rel = _release(floor) if floor else None
    at_floor = bool(floor_rel) and _at_least(got, floor_rel) and _at_least(floor_rel, got)
    below_floor = bool(floor) and (not _at_least(got, floor_rel or ()) or (pre and at_floor))
    if floor:
        try:   # PEP 440 order where packaging is importable, as the runtime decides (Codex r4 L2: 3.2.2.post1.dev1)
            from packaging.version import Version
            below_floor = Version(version.strip().lstrip("v")) < Version(floor)
        except Exception:
            pass
    if below_floor:
        return (f"the bundled FiberHMM {version} is below the supported floor {floor} (FIBERHMM_REQUIREMENT): "
                f"bundle a supported release (FB_FIBERHMM)")
    below = fiberhmm_tested_below(root)
    if below and _at_least(got, _release(below) or ()):
        return (f"the bundled FiberHMM {version} is at or above the tested bound {below} "
                f"(FIBERHMM_TESTED_BELOW): bundle a tested release (FB_FIBERHMM)")
    return ""


def build_info(flavor: str, version: str, platform: str, fiberhmm_version: str = "", commit: str = "",
               environ=None, source: dict | None = None, source_root: Path | None = None) -> dict:
    """`source_root`: the tree being packaged (default: the one holding this script); its packaging/source.json and
    its git commit time give the build's source commit and default build number."""
    env = os.environ if environ is None else environ
    root = Path(source_root) if source_root else HERE.parent
    record = (source_record(root / "packaging" / "source.json") if source is None else source)
    if source is None and not record.get("committed_at"):
        when = commit_time(root)
        if when is not None:
            record = {**record, "committed_at": when}
    source_commit = str(record.get("commit") or "").strip()
    return {
        "schema": SCHEMA,
        "flavor": flavor,
        "channel": flavor,
        "version": version,
        "build": (env.get("FB_BUILD_NUMBER") or default_build_number(record)).strip(),
        "commit": commit or source_commit or None,
        # An archived tree's source commit (also when --commit names the export's own repository commit).
        "source_commit": source_commit or commit or None,
        "platform": platform,
        "fiberhmm_version": fiberhmm_version or None,
        "fiberhmm_min_version": fiberhmm_minimum(root) or None,
        "fiberhmm_tested_below": fiberhmm_tested_below(root) or None,
        "update_manifest_url": (env.get("FB_UPDATE_URL") or "").strip(),
        "update_repo": (env.get("FB_UPDATE_REPO") or "").strip(),
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out")
    parser.add_argument("--flavor")
    parser.add_argument("--version")
    parser.add_argument("--platform", help="macos-arm64, windows-x64, ...")
    parser.add_argument("--fiberhmm-version", default="")
    parser.add_argument("--commit", default="")
    parser.add_argument("--source-root", default="", help="the FiberBrowser tree being packaged (default: this one)")
    parser.add_argument("--check-fiberhmm", metavar="VERSION", default=None,
                        help="only check that a FiberHMM version is below the tested bound (exit 1 if not)")
    args = parser.parse_args(argv)
    root = Path(args.source_root) if args.source_root else HERE.parent
    if args.check_fiberhmm is not None:
        problem = fiberhmm_range_problem(args.check_fiberhmm, root)
        print(f"  error: {problem}" if problem else
              f"  FiberHMM {args.check_fiberhmm}: below the tested bound {fiberhmm_tested_below(root) or '?'}")
        return 1 if problem else 0
    missing = [f"--{n}" for n in ("out", "flavor", "version", "platform") if not getattr(args, n)]
    if missing:
        parser.error(f"the following arguments are required: {', '.join(missing)}")
    if args.fiberhmm_version:
        problem = fiberhmm_range_problem(args.fiberhmm_version, root)
        if problem:
            print(f"  error: {problem}")
            return 1
    info = build_info(args.flavor, args.version, args.platform, args.fiberhmm_version, args.commit,
                      source_root=Path(args.source_root) if args.source_root else None)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(info, indent=2) + "\n")
    print(f"  build info: {info['channel']} {info['version']} build {info['build']} ({info['platform']}) -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
