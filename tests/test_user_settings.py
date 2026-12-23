"""~/.fiberhmm/browser_settings.json: machine-level FiberHMM source and token opt-out."""
import json

import pytest

from services import user_settings


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "browser_settings.json"
    monkeypatch.setenv("FIBERBROWSER_SETTINGS", str(path))
    monkeypatch.delenv("FIBERBROWSER_NO_TOKEN", raising=False)
    monkeypatch.delenv("FIBERHMM_SOURCE_DIR", raising=False)
    monkeypatch.setattr(user_settings, "_cache", None)

    def write(data):
        path.write_text(json.dumps(data) if not isinstance(data, str) else data)
        monkeypatch.setattr(user_settings, "_cache", None)
    return write


def test_defaults_without_a_settings_file(settings_file):
    assert user_settings.token_disabled_by_user() is False
    assert user_settings.fiberhmm_source_dir() is None


def test_settings_file_turns_the_token_off_only_when_explicitly_false(settings_file):
    settings_file({"require_token": False})
    assert user_settings.token_disabled_by_user() is True
    settings_file({"require_token": "false"})       # a string is not an explicit JSON false
    assert user_settings.token_disabled_by_user() is False


def test_env_var_turns_the_token_off(settings_file, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_NO_TOKEN", "1")
    assert user_settings.token_disabled_by_user() is True


def test_fiberhmm_source_dir_env_wins_over_settings(settings_file, monkeypatch, tmp_path):
    settings_file({"fiberhmm_source_dir": "/from/settings"})
    assert user_settings.fiberhmm_source_dir() == "/from/settings"
    monkeypatch.setenv("FIBERHMM_SOURCE_DIR", "/from/env")
    assert user_settings.fiberhmm_source_dir() == "/from/env"


def _make_complete_fiberhmm_tree(root):
    """Minimal FiberHMM tree satisfying CORE_REQUIREMENTS and the scan:peaks contract."""
    from services import fiberhmm_runtime as runtime

    pkg = root / "fiberhmm"
    (pkg / "inference" / "consensus").mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('__version__ = "3.3.2"\n')
    (pkg / "inference" / "__init__.py").write_text("")
    (pkg / "inference" / "strand_rescue.py").write_text("")
    (pkg / "inference" / "consensus" / "workflow.py").write_text("")
    all_features = list(runtime.CORE_REQUIREMENTS["features"]) + list(runtime._SCAN_PEAKS_FEATURES)
    by_module: dict[str, list[str]] = {}
    for feature in all_features:
        by_module.setdefault(feature["module"], []).extend(feature.get("names") or [])
    for module, names in by_module.items():
        path = root.joinpath(*module.split(".")).with_suffix(".py")
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            seen = []
            for n in names:
                if n not in seen:
                    seen.append(n)
            path.write_text("".join(f"def {n}(*a, **k):\n    pass\n" for n in seen))
    return root


def _make_stale_fiberhmm_tree(root):
    """Stale FiberHMM 3.0.0 tree without fiberhmm.scan (must not break scan_peaks)."""
    pkg = root / "fiberhmm"
    (pkg / "inference").mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('__version__ = "3.0.0"\n')
    (pkg / "inference" / "__init__.py").write_text("")
    (pkg / "inference" / "strand_rescue.py").write_text("")
    return root


def test_settings_source_dir_feeds_fiberhmm_discovery(settings_file, tmp_path):
    tree = _make_complete_fiberhmm_tree(tmp_path / "FiberHMM")
    settings_file({"fiberhmm_source_dir": str(tree)})
    from services.fiberhmm_runtime import bundled_fiberhmm_root
    assert bundled_fiberhmm_root() == tree.resolve()


def test_stale_fiberhmm_source_dir_without_scan_falls_back_with_warning(settings_file, tmp_path, monkeypatch):
    """A browser_settings.json naming a stale fiberhmm_source_dir without fiberhmm.scan
    must fall back to the bundled/installed FiberHMM with a clear warning."""
    from services import app_build, fiberhmm_runtime as runtime

    monkeypatch.setattr(app_build, "is_packaged", lambda: False)
    monkeypatch.setattr(runtime, "_CONFIGURED_ROOT", None)
    monkeypatch.setattr(runtime, "_WARNED_STALE_FALLBACKS", set())

    stale = _make_stale_fiberhmm_tree(tmp_path / "stale_fh_300")
    installed = _make_complete_fiberhmm_tree(tmp_path / "installed_fh_332")
    monkeypatch.setattr(runtime, "default_package_dir", lambda exclude=(): installed / "fiberhmm")
    settings_file({"fiberhmm_source_dir": str(stale)})

    sel = runtime.fiberhmm_selection()
    assert sel["source"] == "installed"
    assert sel["root"] is None
    assert sel["requested"] == {"source": "settings", "path": str(stale)}
    assert sel["package_dir"] == str((installed / "fiberhmm").resolve())
    assert any(
        "WARNING:" in n and "fiberhmm.scan" in n and "falling back" in n
        for n in sel["notices"]
    ), sel["notices"]

    with pytest.warns(RuntimeWarning, match=r"Stale fiberhmm_source_dir.*fiberhmm\.scan.*falling back"):
        assert runtime.configure_fiberhmm_runtime() is None

    lines = []
    runtime.log_fiberhmm_runtime(printer=lines.append)
    assert any("WARNING:" in line and "fiberhmm.scan" in line for line in lines), lines


def test_stale_settings_fallback_edge_cases(settings_file, tmp_path, monkeypatch):
    """Stale settings fallback edge cases:
    - Tilde-expanded stale path on sys.path is excluded from default_package_dir.
    - Non-tree settings path ('.') does NOT strip '.' from sys.path.
    - Partial fiberhmm.scan tree missing scan:peaks symbols still triggers fallback.
    - strict=True raises ValueError when a stale fiberhmm was already imported.
    """
    import sys
    from types import SimpleNamespace
    from services import app_build, fiberhmm_runtime as runtime

    monkeypatch.setattr(app_build, "is_packaged", lambda: False)
    monkeypatch.setattr(runtime, "_CONFIGURED_ROOT", None)
    monkeypatch.setattr(runtime, "_WARNED_STALE_FALLBACKS", set())

    # 1. Invalid non-tree setting '.' must never strip '.' from sys.path.
    installed = _make_complete_fiberhmm_tree(tmp_path / "installed_fh_332")
    monkeypatch.setattr(runtime, "default_package_dir", lambda exclude=(): installed / "fiberhmm")
    settings_file({"fiberhmm_source_dir": "."})
    fake_sys_path = [".", str(installed)]
    monkeypatch.setattr(sys, "path", fake_sys_path)
    runtime.configure_fiberhmm_runtime()
    assert "." in fake_sys_path

    # 2. Partial scan tree (has CORE_REQUIREMENTS scan modules but lacks PeaksModule/run_units)
    #    must still be detected as missing scan:peaks and fall back.
    partial = tmp_path / "partial_scan"
    pkg = partial / "fiberhmm"
    (pkg / "inference" / "consensus").mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('__version__ = "3.1.9"\n')
    (pkg / "inference" / "__init__.py").write_text("")
    (pkg / "inference" / "strand_rescue.py").write_text("")
    (pkg / "inference" / "consensus" / "workflow.py").write_text("")
    for feature in runtime.CORE_REQUIREMENTS["features"]:
        path = partial.joinpath(*feature["module"].split(".")).with_suffix(".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"def {n}(*a, **k):\n    pass\n" for n in feature.get("names") or []))
    settings_file({"fiberhmm_source_dir": str(partial)})
    sel = runtime.fiberhmm_selection()
    assert sel["source"] == "installed"
    assert any("fiberhmm.scan" in n and "falling back" in n for n in sel["notices"]), sel["notices"]

    # 3. strict=True rejects an already-imported stale fiberhmm module during fallback.
    stale_mod = SimpleNamespace(__file__=str(partial / "fiberhmm" / "__init__.py"))
    monkeypatch.setitem(sys.modules, "fiberhmm", stale_mod)
    with pytest.raises(ValueError, match=r"FiberHMM runtime mismatch.*Restart FiberBrowser"):
        runtime.configure_fiberhmm_runtime(strict=True)

    # 4. Tilde-expanded stale path on sys.path is properly excluded by default_package_dir.
    monkeypatch.undo()
    home_dir = tmp_path / "fake_home"
    stale_home_tree = _make_stale_fiberhmm_tree(home_dir / "old_fh")
    real_installed = _make_complete_fiberhmm_tree(tmp_path / "site_fh")
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setattr(runtime, "_CONFIGURED_ROOT", None)
    monkeypatch.setattr(sys, "path", [str(stale_home_tree), str(real_installed)])
    found = runtime.default_package_dir(exclude=("~/old_fh",))
    assert found == (real_installed / "fiberhmm").resolve()


def test_stale_fiberhmm_source_dir_does_not_break_scan_peaks(tmp_path):
    """Cold-start subprocess with browser_settings.json naming a stale fiberhmm_source_dir
    without fiberhmm.scan: server falls back to installed FiberHMM, warns clearly, and
    POST /api/scan_peaks succeeds (HTTP 200) instead of ModuleNotFoundError."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    pytest.importorskip("fiberhmm.scan")

    repo_root = Path(__file__).resolve().parent.parent
    demo_bam = repo_root / "browser" / "data" / "demo" / "napa_ddda.bam"
    stale = _make_stale_fiberhmm_tree(tmp_path / "stale_fiberhmm_300")
    settings_path = tmp_path / "browser_settings.json"
    settings_path.write_text(json.dumps({"fiberhmm_source_dir": str(stale)}))

    probe_code = f"""
import io, json, sys, warnings
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, {str(stale)!r})
sys.path.insert(0, {str(repo_root)!r})
sys.path.insert(0, {str(repo_root / 'browser')!r})

with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    from services.fiberhmm_runtime import configure_fiberhmm_runtime, fiberhmm_selection, log_fiberhmm_runtime
    configured = configure_fiberhmm_runtime()
    sel = fiberhmm_selection()
    buf = io.StringIO()
    with redirect_stdout(buf):
        log_fiberhmm_runtime()
    startup_stdout = buf.getvalue()

import fiberhmm
import fiberhmm.scan
from fastapi import FastAPI
from starlette.testclient import TestClient
from routers.clustering import router as clustering_router
from state import get_state
from state.browser_state import BrowserState

app = FastAPI()
app.include_router(clustering_router)
state = BrowserState(None, None, None, None)
state.add_dataset("demo", {str(demo_bam)!r}, "Demo BAM")
app.dependency_overrides[get_state] = lambda: state

client = TestClient(app)
resp = client.post(
    "/api/scan_peaks",
    params={{
        "chrom": "chr19",
        "start": 47514000,
        "end": 47518000,
        "dataset_id": "demo",
        "spanning": "false",
    }},
    json={{"signal_source": "accessibility", "execution_engine": "scan"}},
)
body = resp.json() if resp.status_code == 200 else {{}}
print(json.dumps({{
    "configured": configured,
    "source": sel["source"],
    "notices": sel["notices"],
    "warnings": [str(w.message) for w in caught],
    "startup_stdout": startup_stdout,
    "fiberhmm_file": str(Path(fiberhmm.__file__).resolve()),
    "stale_dir": str(Path({str(stale)!r}).resolve()),
    "status_code": resp.status_code,
    "execution_engine": body.get("execution_engine"),
    "peaks": len(body.get("peaks", [])) if resp.status_code == 200 else None,
    "body_error": resp.text[:300] if resp.status_code != 200 else None,
}}))
"""
    env = dict(os.environ)
    env["FIBERBROWSER_SETTINGS"] = str(settings_path)
    env.pop("FIBERHMM_SOURCE_DIR", None)
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["configured"] is None
    assert payload["source"] == "installed"
    assert not payload["fiberhmm_file"].startswith(payload["stale_dir"])
    assert payload["status_code"] == 200, payload
    assert payload["execution_engine"] == "scan:peaks", payload
    assert payload["peaks"] is not None and payload["peaks"] > 0, payload
    assert any("fiberhmm.scan" in n and "falling back" in n for n in payload["notices"]), payload
    stale_warns = [w for w in payload["warnings"] if "Stale fiberhmm_source_dir" in w]
    assert len(stale_warns) == 1, payload["warnings"]
    assert "Stale fiberhmm_source_dir" not in payload["startup_stdout"], (
        f"Expected single startup warning without duplicate stdout print: {payload['startup_stdout']!r}"
    )


def test_invalid_settings_file_is_ignored(settings_file, capsys):
    settings_file("{not json")
    assert user_settings.load_user_settings() == {}
    assert "ignoring it" in capsys.readouterr().err
