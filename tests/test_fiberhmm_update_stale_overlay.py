"""An app updated past its stored FiberHMM overlays (3.1.2 regression tests).

FiberBrowser 3.1.0 and 3.1.0-era apps installed FiberHMM 3.1.0 and 3.2.1 overlays. FiberBrowser 3.1.1 needs FiberHMM
3.2.2 or newer, so those overlays no longer load and the app falls back to its bundled FiberHMM. The stored settings
still name them (``overlay_version`` 3.2.1, ``previous_overlay_version`` 3.1.0). In 3.1.1, every write of the
``fiberhmm`` settings re-validated the stored versions against the new floor, so installing the offered FiberHMM 3.3.0
failed with "Unsupported FiberHMM overlay version." after the download, the bundled FiberHMM stayed in use, and the
same update was offered again at the next check. "Use bundled FiberHMM" failed the same way.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from services import app_settings
from services import fiberhmm_runtime as runtime
from services import fiberhmm_update as updater
from test_fiberhmm_update import finish_install, index, package_files  # noqa: F401  (the fake PyPI fixture)


def _stale_overlay(version):
    site = updater.overlays_dir() / version / 'site'
    for name, data in package_files(version).items():
        dest = site / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(data)
    return site


@pytest.fixture
def stale_state(index, monkeypatch):  # noqa: F811
    """The settings and overlay folders of an app updated from 3.1.0 (overlays 3.1.0 and 3.2.1 installed)."""
    for version in ('3.1.0', '3.2.1'):
        _stale_overlay(version)
    path = app_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"fiberhmm": {"overlay_version": "3.2.1", "previous_overlay_version": "3.1.0", '
                    '"source": "updated"}}')
    monkeypatch.setattr(runtime, '_APP_CHOICE', None)
    return index


def test_stale_overlay_falls_back_and_says_why(stale_state):
    selection = runtime.fiberhmm_selection()
    assert selection['source'] == 'bundled' and selection['version'] == '3.2.2'
    assert 'Updated FiberHMM 3.2.1 could not load' in selection['notices'][0]


def test_install_after_an_app_update_past_stale_overlays(stale_state, monkeypatch):
    stale_state.publish('3.3.0')
    check = updater.check(force=True)
    assert check['status'] == 'update_available' and check['latest'] == '3.3.0' and check['current'] == '3.2.2'
    job = finish_install()
    assert job['state'] == 'ready', job
    stored = app_settings.load()['fiberhmm']
    assert stored['source'] == 'updated' and stored['overlay_version'] == '3.3.0'
    # The stale overlay is not kept as the one to go back to: it can't load in this app.
    assert stored['previous_overlay_version'] == ''
    # The restart runs the new overlay, prunes the stale folders, and nothing is offered again.
    monkeypatch.setattr(runtime, '_APP_CHOICE', None)
    monkeypatch.setattr(runtime, '_OVERLAY_CHECKS', {})
    selection = runtime.fiberhmm_selection()
    assert selection['source'] == 'updated' and selection['version'] == '3.3.0' and not selection['notices']
    assert sorted(p.name for p in updater.overlays_dir().iterdir()) == ['3.3.0']
    assert updater.check(force=True)['status'] == 'up_to_date'


def test_revert_from_stale_overlay_settings(stale_state, monkeypatch):
    assert updater.revert()['state'] == 'ready'
    stored = app_settings.load()['fiberhmm']
    assert stored['source'] == 'bundled' and stored['overlay_version'] == '' and stored['previous_overlay_version'] == ''
    monkeypatch.setattr(runtime, '_APP_CHOICE', None)
    selection = runtime.fiberhmm_selection()
    assert selection['source'] == 'bundled' and not selection['notices']
    assert not any(updater.overlays_dir().iterdir())


def test_settings_writes_and_runtime_paths_work_with_stale_overlay_settings(stale_state):
    """Settings writes, worker environments and the strict runtime set-up (what scans and analyses go through)
    never fail over a stale stored overlay; a stale previous overlay written explicitly is stored as none."""
    app_settings.update('performance', {'mode': 'auto'})
    app_settings.update('downloads', {'warn_bytes': None})
    app_settings.update('fiberhmm', {'source': 'bundled'})   # Settings > FiberHMM: bundled
    app_settings.update('fiberhmm', {'previous_overlay_version': '3.1.0'})   # a stale keep marker is dropped
    assert app_settings.load()['fiberhmm']['previous_overlay_version'] == ''
    assert runtime.worker_environment()[runtime.ACTIVE_CHOICE_ENV] == '["bundled", "", ""]'
    runtime.configure_fiberhmm_runtime(strict=True)


def test_newly_requested_overlay_versions_stay_strict(stale_state):
    for bad in ('3.1.0', '3.4.0', '9.0.0', '../x', '3.3.0rc1'):
        with pytest.raises(ValueError):
            app_settings.update('fiberhmm', {'overlay_version': bad})


REAL_WHEEL = os.environ.get('FIBERBROWSER_TEST_FIBERHMM_330_WHEEL', '')


@pytest.mark.skipif(not REAL_WHEEL, reason='set FIBERBROWSER_TEST_FIBERHMM_330_WHEEL to the FiberHMM 3.3.0 wheel')
def test_the_real_fiberhmm_330_wheel_installs_over_stale_overlays_and_runs(stale_state, monkeypatch):
    """The owner's case end to end with the released wheel: offered, verified, activated over the stale settings,
    and imported by a fresh (restarted) interpreter, whose feature check passes."""
    data = Path(REAL_WHEEL).read_bytes()
    entry = stale_state.publish('3.3.0')
    path = '/' + entry['filename']
    stale_state.routes[path] = data
    entry['digests']['sha256'] = hashlib.sha256(data).hexdigest()
    stale_state.save()
    assert updater.check(force=True)['latest'] == '3.3.0'
    job = finish_install()
    assert job['state'] == 'ready', job
    site = updater.overlay_site('3.3.0')
    assert runtime.check_overlay(site, '3.3.0') is None
    code = '''
import sys, json
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from services import app_build, fiberhmm_runtime as r
app_build.is_packaged = lambda: True
app_build.build_info = lambda: {'fiberhmm_min_version': '3.2.2'}
r.default_package_dir = lambda exclude=(): Path(sys.argv[2]) / 'fiberhmm'
r.configure_fiberhmm_runtime(strict=True)
import fiberhmm
from fiberhmm.inference.consensus.bam import resolve_ddda_cpg_policy
sel = r.fiberhmm_selection()
print(json.dumps([fiberhmm.__version__, sel['source'], sel['missing'], sel['notices'],
                  str(Path(fiberhmm.__file__).parent)]))
'''
    env = {**os.environ, 'FIBERBROWSER_APP_SETTINGS': str(app_settings.settings_path())}
    env.pop('PYTHONPATH', None)
    result = subprocess.run([sys.executable, '-c', code, str(runtime.BROWSER_DIR), str(stale_state.bundle)],
                            capture_output=True, text=True, env=env, cwd=str(stale_state.bundle))
    assert result.returncode == 0, result.stderr[-2000:]
    version, source, missing, notices, where = json.loads(result.stdout.strip().splitlines()[-1])
    assert (version, source, missing, notices) == ('3.3.0', 'updated', [], [])
    assert Path(where) == site / 'fiberhmm'
