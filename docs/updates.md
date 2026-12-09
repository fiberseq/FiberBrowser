# Updates and the FiberHMM FiberBrowser runs

[← Docs index](index.md) · [What's new in 3.1](whats-new.md)

## Which FiberHMM runs

FiberBrowser runs FiberHMM in its own process for footprint classes, chemistry detection, consensus BAM export and
DAF-seq runs. Which FiberHMM depends on how FiberBrowser was installed.

**The Mac app and the Windows app** (packaged apps) bring their own FiberHMM and use it by default:

1. `FIBERHMM_SOURCE_DIR` (an environment variable naming a FiberHMM source tree), when set;
2. else the app's own choice: **Settings > Analysis & Reproducibility > FiberHMM & Updates > FiberHMM**: *Bundled
   (default)* or *Custom path…* (a FiberHMM source tree). It is kept in `~/.fiberhmm/app_settings.json` and takes
   effect when the app restarts;
3. else a verified FiberHMM update selected here, or the bundled FiberHMM.

`fiberhmm_source_dir` in `~/.fiberhmm/browser_settings.json` does **not** apply to the apps: that file is for
FiberBrowser started from source or pip, and scripts.

**FiberBrowser from pip or a source checkout** (`fiberbrowser`, `python browser.py`):

1. `FIBERHMM_SOURCE_DIR`;
2. else `fiberhmm_source_dir` in `~/.fiberhmm/browser_settings.json`;
3. else the `fiberhmm` package installed in FiberBrowser's Python.

**What a build needs.** Each build declares the FiberHMM features it needs (FiberHMM 3.2.2 or later, with its scan, nucleosome, association and lift modules, for every 3.1 build; a plugin
pack adds its own in its `fiberbrowser-pack.json`, ARCHITECTURE.md). The FiberHMM chosen above is checked from its
files when FiberBrowser starts. An app whose custom FiberHMM lacks something falls back to its bundled FiberHMM and
says so in one line (in the server log, in Settings and in About), for example:

> Custom FiberHMM at /src/FiberHMM lacks the provenance API; using the bundled FiberHMM 3.3.1.

A pip or source run keeps the FiberHMM it was given and says what won't work with it. Nothing runs silently without
the features it needs.

**Where to see it.** Settings > FiberHMM & Updates shows the FiberHMM in use (version, folder, why) and any notice;
About shows it too, and the server prints it at startup.

## Updating

**The apps.** *FiberBrowser > Check for Updates…* (or the button in Settings > FiberHMM & Updates, or *Check for
updates* in the command palette) shows whether a newer build of your app's channel is out, with its notes.
**Install and restart**, when available, downloads and verifies the update, saves your session, and starts a
detached helper that installs after FiberBrowser exits and relaunches it with your session. The Mac app requires
a signed zip from the same FiberBrowser Team ID (`D57M2AHZJ2`) and a passing Gatekeeper assessment; Windows requires
a valid Authenticode signature from the build's trusted FiberBrowser signer and uses the NSIS installer silently. Cancellation is available until handoff. Failed checks show the
reason; on Mac the verified DMG opens for manual installation.

**Download** remains available: it fetches the DMG (Mac) or installer (Windows) to Downloads and checks its SHA-256;
**Open the disk image** mounts the DMG; **Run the installer** starts the Windows installer. Quit FiberBrowser and finish the manual install as usual. Your
settings, sessions and Library are kept. FiberHMM can also be updated independently (below). Maintainers:
see [packaging/README.md](../packaging/README.md#in-app-update-releases) for the signed update procedure.

![The Software update dialog with Install and restart and a manual download](images/updates/update-prompt.png)

The screenshot uses a simulated update offer. It does not announce a released
version. In normal use, read the notes, then choose **Install and restart**.
The app downloads and verifies the package before saving the session and
handing off the install. **Cancel** is available during download and verification.
If saving or restarting fails, the dialog says why and can offer **Retry restart**.
Referenced BAMs, maps and large scan directories must still be available when
the saved session reopens. See [Session migration](workflows/session-migration.md).

A quiet check also runs when the app starts (once, a few seconds after the window opens). It shows a one-line note
only when there is an update or the check needs you to sign in. Turn it off with **Check for updates at startup**
(Settings > FiberHMM & Updates).

**pip.** Update both packages in FiberBrowser's Python:

```bash
pip install -U fiberbrowser "fiberhmm[consensus]>=3.2.2,<4"
```

(`pip install -U fiberhmm` updates FiberHMM alone; FiberHMM's own commands also tell pip users when a newer FiberHMM
is out, `FIBERHMM_NO_UPDATE_CHECK=1` turns that off.) The update check tells a pip install that a newer FiberBrowser
is out and gives this command instead of a download.

**The check at startup: on in the apps, off in source runs.** Until you set **Check for updates at startup**, it
follows how FiberBrowser runs: **on** in the Mac app and the Windows app, **off** when FiberBrowser runs from source
or a pip install (`python browser.py`, `fiberbrowser`, scripts that start a server), so those stay quiet. *Check for
Updates…* (the button in Settings > FiberHMM & Updates, or the command palette) works in every kind of run. Once you
set the switch, your choice is kept in `~/.fiberhmm/app_settings.json` (`"updates": {"check_at_startup": …}`) and
applies to every FiberBrowser on this computer; remove that key to go back to the default.

### FiberHMM updates

The same update check also queries `https://pypi.org/pypi/fiberhmm/json` for the newest stable,
non-yanked `fiberhmm` wheel in the range this build was tested with: at or above the build's minimum and
below its tested upper bound (FiberHMM 3.2.2 up to, not including, 3.4 for FiberBrowser 3.1.2 and 3.1.3; the build info
records both as `fiberhmm_min_version` and `fiberhmm_tested_below`). It compares that release with the FiberHMM in
use. In the apps it also reads the release's PyPI metadata (`/pypi/fiberhmm/<version>/json`) and offers it only
when the bundled environment meets its `Requires-Dist` (with the consensus extra) and `Requires-Python`; otherwise
it offers the newest release that does, and names the one that needs a newer app. Network failures are logged silently and do not
block startup; the startup switch and check cadence apply to both packages.

In the Mac and Windows apps, **Update FiberHMM to X.Y.Z** verifies the wheel's SHA-256 from PyPI,
checks its declared requirements against the bundled environment (including the consensus extra),
and runs the startup feature/import check in a separate process. It installs no dependencies.
If requirements cannot be met, it says “FiberHMM X.Y.Z needs a newer FiberBrowser app; update the app”.
Only a passing update is activated. Files are staged and atomically renamed into
`fiberhmm/<version>/site` beside the app settings, outside the signed bundle; the selected version
is saved in `app_settings.json`. **Restart FiberBrowser** saves and restores the session using
the app updater's restart flow. The running process, and jobs it started, keep their FiberHMM until restart.

Settings shows **bundled X** or **updated Y** and offers **Use bundled FiberHMM**. After going back, the release
you left stays offered in Settings and the update dialog but is not announced in the banner again. Old overlays
are pruned, retaining the active and previous versions; overlays an earlier app installed that this one can't
load are removed and never block an install. A broken overlay automatically falls back
to bundled FiberHMM at startup, with a notice in Settings and the log. So does an overlay no newer than the FiberHMM
the app bundles (an app update that bundles a newer FiberHMM): "Using the bundled FiberHMM 3.3.1 (newer than the
installed update 3.3.0)." `FIBERHMM_SOURCE_DIR` and
**Custom path** always take precedence; install, revert and restart actions for overlays are
unavailable while either override is selected. Public and lab visitors cannot use these routes.

Source and pip runs show the `pip install -U "fiberhmm[consensus]>=3.2.2,<3.4"` command (the tested range) for
FiberBrowser's Python, without modifying that environment themselves. The package itself still allows
`fiberhmm[consensus]>=3.2.2,<4`, so pip can take a later FiberHMM 3.x; such a FiberHMM gets a note at startup.

### Privacy

A check is a plain HTTPS GET of the channel's update manifest (and, for a channel on GitHub, of GitHub's release
metadata), alongside the PyPI FiberHMM JSON request. Nothing about this computer, its data or how FiberBrowser is used is sent. The welcome screen's
*update available* note uses the same check (and so is off by default in source runs). Turn the check at startup
off in Settings; `FIBERBROWSER_NO_UPDATE_CHECK=1`
turns every check off (the welcome note, the startup check and *Check for Updates…*). Public and lab servers never
offer these settings to their visitors.

## Channels and the update manifest

Every build has a **channel**, its flavour (`public`, or a plugin pack's). Each channel has a small JSON update
manifest, made from the built files by `tools/make_update_manifest.py`:

```json
{"schema": "fiberbrowser.update.v1", "channel": "public", "version": "3.1.0", "build": "20261005.1432",
 "released": "2026-10-05", "notes": "Short plain-text notes.", "notes_url": "https://…",
 "minimum_macos": "14.0",
 "downloads": {
   "macos-arm64": [{"kind": "dmg", "name": "FiberBrowser-3.1.0-arm64.dmg", "sha256": "…", "size": 190000000},
                   {"kind": "zip", "name": "FiberBrowser-3.1.0-arm64.zip", "sha256": "…", "size": 185000000}],
   "windows-x64": [{"kind": "installer", "name": "FiberBrowser-3.1.0-Setup.exe", "sha256": "…", "size": 330000000}]}}
```

A newer `version` is an update; on the same version a newer `build` is too (a rebuild). A Mac older than
`minimum_macos` is told so instead of getting a DMG it can't open. Files are named: the app finds them among the
release's assets, or next to the manifest; `--base-url` gives https links instead.

Where the app looks for the manifest, first match wins:

1. `FIBERBROWSER_UPDATE_URL`;
2. **Update manifest** in Settings > FiberHMM & Updates;
3. the address the build was made with (`FB_UPDATE_URL`, below);
4. the latest GitHub release of the channel's repository, the manifest being one of its assets
   (`fiberbrowser-update-<channel>.json`). The public channel reads
   [fiberseq/FiberBrowser](https://github.com/fiberseq/FiberBrowser) releases without signing in.

Steps 1-3 take an `https://` address, a `file://` address or a plain path, so a manifest can sit on a shared drive
or in a synced folder next to the files it lists.

### Signing in to GitHub (private channels)

A channel whose releases are private needs a GitHub account that can read its repository. FiberBrowser tries, in this
order, moving on when GitHub refuses one:

1. **The GitHub CLI**: if `gh` is installed and signed in (`gh auth login`), its token is used. Nothing to set up.
2. **A personal access token**: create a fine-grained token with read-only access to that repository (*Repository
   permissions > Contents: Read-only*) and paste it once in Settings > FiberHMM & Updates > **GitHub token**. It is
   kept in the OS keychain (the macOS Keychain; the Windows Credential Manager for the Windows app; a `keyring`
   backend elsewhere), never in a settings file, a log or a session.
3. **GitHub sign-in (OAuth device flow)**: not built in. It needs the organisation to register an OAuth App (with
   device flow enabled) and give its client ID, which then goes in `FIBERBROWSER_GITHUB_OAUTH_CLIENT_ID` or the
   build's `github_oauth_client_id` (`services/github_auth.py` `device_flow_client_id` is the hook). Never use another
   project's client ID.

Settings says when no account is signed in or the token is refused (*Sign in to check for … updates*); the check
never fails silently. The token is sent only to `api.github.com`: release downloads redirect to GitHub's storage, and
FiberBrowser follows those redirects itself without the token.

## Publishing an update (maintainers)

1. Build: `bash packaging/macos/build_app.sh` (the DMG and signed/stapled app zip) and the Windows app (`packaging/windows/build_wsl_distro.sh`,
   then `build_installer.sh`). Each build writes its channel, version and build number into the app
   (`Contents/Resources/fiberbrowser-build.json`; `/opt/fiberbrowser/share/fiberbrowser/build.json` in the WSL
   distribution, `packaging/write_build_info.py`). Their presence is what makes the app use its bundled FiberHMM
   by default; `check_app.sh` and `check_distro.sh` check it. Optional: `FB_BUILD_NUMBER` (default: the source
   commit's UTC time, so the Mac and Windows builds of one commit share it; one manifest serves both),
   `FB_UPDATE_URL` (a manifest address baked into the build), `FB_UPDATE_REPO` (another GitHub repository).
2. The manifest:

   ```bash
   python3 tools/make_update_manifest.py --channel public \
       --build-info build/macos/dist/FiberBrowser.app/Contents/Resources/fiberbrowser-build.json \
       --build-info build/windows/context/build.json \
       --notes-file notes.txt --notes-url https://github.com/fiberseq/FiberBrowser/releases/tag/v3.1.0 \
       --out fiberbrowser-update-public.json \
       build/macos/dist/FiberBrowser-3.1.0-arm64.dmg build/macos/dist/FiberBrowser-3.1.0-arm64.zip \
       build/windows/FiberBrowser-3.1.0-Setup.exe
   ```

3. Publish the files and the manifest together. On GitHub (push the tag `v3.1.0` first):

   ```bash
   python3 tools/publish_release.py --channel public --tag v3.1.0 \
       --manifest fiberbrowser-update-public.json --notes-file notes.md \
       build/macos/dist/FiberBrowser-3.1.0-arm64.dmg build/macos/dist/FiberBrowser-3.1.0-arm64.zip \
       build/windows/FiberBrowser-3.1.0-Setup.exe --dry-run
   ```

   `--dry-run` prints the exact `gh release create` it would run and runs nothing; drop it to publish (it asks
   before uploading). It refuses a manifest whose files, checksums, channel or version don't match. On a shared
   folder instead: copy the files and the manifest there and point `FIBERBROWSER_UPDATE_URL` or the setting (or
   `FB_UPDATE_URL` at build time) at the manifest.

## Bundled analysis requirements

Every release uses the public update channel and includes the full analysis pack.
Its FiberHMM requirements are declared in `browser/lab/fiberbrowser-pack.json`:
the NFR engine (`fiberhmm.inference.accessibility`, schema
`fiberhmm.accessibility.preview.v1` or newer) and the provenance API
(`fiberhmm.io.provenance`). A packaged app uses its bundled FiberHMM by default.
