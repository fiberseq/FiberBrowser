"""The app builds bundle a tested FiberHMM: FiberHMM 3.3.2 or a later 3.3 release by default (3.2; 3.1.4 pins
==3.3.2, 3.1.3 pinned ==3.3.1), and never a release at or above the tested
bound (FIBERHMM_TESTED_BELOW), whatever the build's FiberHMM requirement resolves to."""
import importlib.util
import json
import re
from pathlib import Path

import pytest

from services import fiberhmm_runtime

ROOT = Path(__file__).resolve().parent.parent
BUNDLED = "fiberhmm[consensus]>=3.3.4,<3.4"


def load_tool():
    spec = importlib.util.spec_from_file_location("write_build_info", ROOT / "packaging" / "write_build_info.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("rel, pattern", [
    ("packaging/macos/build_app.sh", r'FIBERHMM_SPEC="\$\{FB_FIBERHMM:-([^}]*)\}"'),
    ("packaging/windows/build_wsl_distro.sh", r'FH="\$\{FB_FIBERHMM:-([^}]*)\}"'),
    (".github/workflows/release-macos.yml", r"FB_FIBERHMM: \$\{\{ .*\|\| '([^']*)' \}\}"),
])
def test_each_build_bundles_fiberhmm_332_or_a_later_33_by_default(rel, pattern):
    text = (ROOT / rel).read_text()
    found = re.findall(pattern, text)
    assert found == [BUNDLED], f"{rel}: default FiberHMM {found}"
    assert ">=3.2.2,<4" not in "".join(line for line in text.splitlines() if "FB_FIBERHMM" in line)


@pytest.mark.parametrize("rel", ["packaging/macos/build_app.sh", "packaging/windows/build_wsl_distro.sh"])
def test_each_build_stops_on_a_fiberhmm_at_or_above_the_tested_bound(rel):
    text = (ROOT / rel).read_text()
    assert "write_build_info.py" in text and "--check-fiberhmm" in text
    # The check follows the install / download of FiberHMM, before anything is packaged.
    check = text.index("--check-fiberhmm")
    install = text.index('pip_install -q "$FIBERHMM_SPEC"') if "build_app" in rel else text.index("FIBERHMM_VERSION=")
    assert install < check


@pytest.mark.parametrize("version, ok", [
    ("3.2.2", True), ("3.3.0", True), ("3.3.9", True), ("3.3.10.post1", True),
    ("3.4", False), ("3.4.0", False), ("3.4.0rc1", False), ("3.10.0", False), ("4.0.0", False), ("", False), ("x", False),
    # Audit 63 B-L1: below the floor, trailing garbage and an epoch are refused.
    ("3.0.3", False), ("3.3garbage", False), ("1!3.2.2", False), ("3.3.1+local.1", True),
    ("3.2.2rc1", False), ("3.2.2.dev1", False), ("3.2.3rc1", True), ("3.2.2.post1.dev1", True),
])
def test_the_bundled_fiberhmm_must_be_below_the_tested_bound(version, ok):
    tool = load_tool()
    assert fiberhmm_runtime.FIBERHMM_TESTED_BELOW == "3.4"
    assert (tool.fiberhmm_range_problem(version, ROOT) == "") is ok
    assert (tool.main(["--check-fiberhmm", version]) == 0) is ok


def test_build_info_refuses_a_fiberhmm_at_or_above_the_tested_bound(tmp_path):
    tool = load_tool()
    out = tmp_path / "fiberbrowser-build.json"
    args = ["--out", str(out), "--flavor", "public", "--version", "3.1.2", "--platform", "macos-arm64"]
    assert tool.main(args + ["--fiberhmm-version", "3.4.0"]) == 1 and not out.exists()
    assert tool.main(args + ["--fiberhmm-version", "3.2.2"]) == 0
    info = json.loads(out.read_text())
    assert info["fiberhmm_version"] == "3.2.2" and info["fiberhmm_tested_below"] == "3.4"


def test_the_check_reads_the_packaged_trees_own_bound(tmp_path):
    tool = load_tool()
    services = tmp_path / "browser" / "services"
    services.mkdir(parents=True)
    (services / "fiberhmm_runtime.py").write_text('FIBERHMM_TESTED_BELOW = "3.3"\n')
    assert tool.main(["--source-root", str(tmp_path), "--check-fiberhmm", "3.3.0"]) == 1
    assert tool.main(["--source-root", str(tmp_path), "--check-fiberhmm", "3.2.2"]) == 0


@pytest.mark.parametrize("version, ok", [("3.3.1", True), ("3.3garbage", False), ("1!3.2.2", False), ("3.0.3", False),
                                         ("3.3.2.dev1+g1", True), ("3.4.0", False),
                                         ("3.2.2rc1", False), ("3.2.2.dev1", False), ("3.2.2.post1.dev1", True)])
def test_runtime_reads_whole_versions_only(version, ok):
    """Audit 63 B-L1: the runtime's supported/tested checks read a whole PEP 440 version (no epoch)."""
    assert (fiberhmm_runtime.fiberhmm_version_supported(version) and fiberhmm_runtime.fiberhmm_version_tested(version)) is ok
