# StandTerm Desktop evaluation

This Electron evaluation owns a Python backend and opens the existing StandTerm
UI without asking the local operator to paste an access token. It supports a
source-run workflow, an unsigned Windows x64 evaluation installer and a native
Apple Silicon macOS evaluation app/DMG. It is not
a production release or a replacement for `run.sh` / `run.bat`.

The published [0.6.0-dev / Core 2.19.0 evaluation](https://github.com/askac/standterm/releases/tag/desktop-v0.6.0-dev-2.19.0)
provides installers for Windows x64 and Apple Silicon Macs. See its release notes
for validation and signing limits.

Desktop copy and localization are planned in the
[review plan](../docs/desktop_ui_review_plan.md). The text is in `locales/desktop/`;
see the [translation guide](../docs/translations.md).

Choose the language in Core **Settings**. After Save,
Desktop follows that stored preference through its existing Core status polling;
the separate Desktop language menu is removed. Menus, toolbar and capture status
update without restarting Core or interrupting recording. Core's page text retains
its existing next-load language behavior. Open native confirmations keep their
original labels; subsequent dialogs use the synchronized language. Diagnostics
updates when opened or refreshed.

Desktop remembers the main window's normal position, size and maximized state
in `window-<mode>.json` in its profile. Windows and WSL modes keep separate state.
Restored bounds fit the current display's work area; a removed display falls back
to the primary display. Minimized, hidden and fullscreen states are not restored.
Invalid state or a failed write does not prevent startup or shutdown.

A small startup window appears before Core preparation or WSL startup begins.
It uses the cached Desktop language and closes when the main window is ready or
startup fails. Launching the same mode again focuses startup or its setup window
while Core is still starting.

WSL Core offers **Advanced → Use Windows networking (preview)** when WSL interoperability
and `powershell.exe` on its PATH are available. Advanced is collapsed by default;
leaving the checkbox unchecked uses Core networking. Enabling it opens the
first SSH hop through a temporary Windows PowerShell TCP helper. It needs Windows
PowerShell policy to allow that helper and Windows DNS/routing/firewall to permit
the target connection. No Windows SSH server, Python, administrator access, new
listener or firewall rule is required by the relay. The target still needs SSH.

SSH authentication, browser keys, host-key storage and SFTP remain in Core.
Windows `localhost` means the Windows host and never inherits Core's localhost
automatic trust or key setup. Use a host key alias when different hosts share
an address across the two networks. The choice applies to the current connection
and its retries. Browser SSH profiles and history retain it, including settings
import/export. On non-WSL Core environments, the advanced control is hidden and
a retained Windows preference uses Core networking without changing the profile.
When WSL offers the helper and Windows is selected, a connection failure does
not fall back to Core.
Later jump hosts, SSH forwarding targets and local forwarding listeners keep
their existing semantics; selecting Windows does not move those listeners.
This preview is available in WSL browser launches too, under the same conditions.

`tests/windows_network_smoke.py` checks the real Windows binary relay and process
cleanup (Windows Node is only a test fixture dependency).
`tests/ssh_windows_network_smoke.py` additionally needs a local WSL `sshd` binary
to create disposable SSH servers for trust, jump, SFTP and forwarding checks.

Desktop caches the last synchronized language in the mode profile's `language.json`
for startup, setup and recovery before Core is ready. Older Core versions without
the language snapshot field retain that cache; missing or invalid cache uses English.
A cache write failure is logged once per changed preference and does not stop the
active language update. This does not synchronize unrelated browser profiles or
backend modes. Coverage includes custom menus, toolbar labels,
Agent help, Browser Access, Diagnostics, About, external-browser confirmations
and Capture dialogs/status, environment preparation, Core source/recovery, port
selection, Files download notices and native paste confirmation.
Installer preparation and cleanup confirmations use the relevant mode profile's
language. Installer-wide summary/error dialogs use the common language of the
selected modes, or English when they differ. Uninstall considers both Windows
and WSL; missing or invalid preferences use the usual English fallback. This
does not write a shared preference. Raw technical errors, early startup/legacy
installer messages and the external installer UI remain English.

Edit messages in `locales/desktop/`, then run `python scripts/build_ui_messages.py`
from the repository root. Add `--check` to detect a stale catalog without writing.
The regular headless smoke runner checks both Desktop and Core catalogs. The toolbar DOM
check, `desktop/test/toolbar-i18n-browser-smoke.py`, uses the existing Playwright
development environment and mocked native IPC; it does not qualify native
menus, dialogs or installers.
`desktop/test/diagnostics-i18n-browser-smoke.py` checks the actual diagnostics
HTML in both languages, including escaped display data and unchanged event JSON.
It needs Node 22.12+; use `--node <executable>` to select a prepared runtime.
`desktop/test/setup-i18n-browser-smoke.py` uses the same option and checks the
actual setup initialization, progress and cancellation scripts in both languages
for Windows, macOS and WSL. Setup processes and native dialogs are mocked.

## macOS Apple Silicon evaluation

The arm64 DMG contains `StandTermDesktop.app`, Electron and the verified Core
snapshot. Copy the app to a user-owned Applications folder before launching it.
The evaluation uses ad-hoc signing, without Developer ID or notarization; it is
not a Gatekeeper-qualified public release. No signing account or private key is
needed for a local build. Intel/Rosetta acceptance is not implied.

New build filenames pair the independent Desktop and bundled Core versions.
The local 0.5.0 / Core 2.12.1 candidates use that paired label. The published
[macOS Desktop 0.4.3 evaluation](https://github.com/askac/standterm/releases/tag/desktop-v0.4.3)
retains its original filename and does not include the later Core features.
Core source releases and Desktop installer publication are separate.

The published [Windows **0.5.1 / Core 2.13.0-dev** evaluation](https://github.com/askac/standterm/releases/tag/desktop-v0.5.1-2.13.0-dev)
includes ordered SSH jump routes, per-site login cards, shared Direct/node key
controls and opt-in
profile/route saving on Connect. It retains its original development identity.
The Windows **0.5.5-dev / Core 2.16.0** installer was built and
validated with that exact Core identity. The 0.5.0 candidates remain local.

Staging writes `release-identity.json` from the staged package/lock versions and
the manifest-hashed `core_version.py`. The builder revalidates this identity and
fails on missing or inconsistent inputs. Build from the printed stage, not the
source Desktop directory. Package and lock versions remain Desktop-only SemVer
(`0.5.1`), so the combined label cannot change installer upgrade ordering. The
Core qualifier is preserved, and About/Diagnostics continue to show separate
versions. A label alone is not a source or Core bundle identity.

The 0.4.5 evaluation source includes updated Core terminal reads, transcript
splitting, token-tab countdowns, asynchronous launcher status polling and the
experimental IME anchor, plus guarded Desktop clipboard controls. Earlier local
0.4.5 candidates contain Core `2.11.0-dev`; they must not be renamed or presented
as containing Core 2.12.1. Rebuild both platforms and verify their manifests
before publishing paired installers. Real macOS IME candidate placement and
native clipboard/upgrade acceptance remain separate manual checks.

The trusted Desktop status strip disables background timer throttling so notice
expiry and recording indicators stay current when another window has focus.
This also keeps frames updating for its owning window; it is not a capture
permission grant. Core's own preferences, action focus checks and the existing
stop-on-hide/minimize/fullscreen/navigation behavior remain unchanged.

On Windows, Desktop disables Chromium's native window occlusion calculation to
keep the Core view receiving input and producing captures after activation.
Covered windows, other virtual desktops or a locked session may consequently
use more CPU/GPU. Explicit focus checks and hide/minimize capture stops remain
enabled. Recheck this workaround when upgrading Electron.

Native macOS mode is selected automatically, or explicitly with `--backend=macos`.
Local shells start as login shells so their usual profiles (for example
`~/.zprofile` for zsh) supply MacPorts/Homebrew and user command paths even when
the app starts from Finder. The browser/Core launcher's shell behavior is unchanged.
First launch locates an existing native Python 3.10+ with venv/ensurepip support
in MacPorts, Homebrew or PATH, or offers a file chooser. Python must match the
app architecture. The Apple `/usr/bin/python3` developer-tools stub is skipped;
StandTerm does not install Python, package managers, Rosetta or OS components.

After confirmation, setup copies Core and prepares its venv under
`~/Library/Application Support/StandTermDesktop/runtimes/<bundle-sha256>/`.
The interpreter is `tools/.venv_macos/bin/python`. Launcher settings, saved port,
diagnostics and the browser profile live under
`~/Library/Application Support/StandTermDesktopEvaluation/macos/`.
All mutable state stays outside the `.app`. Later launches verify and reuse the
runtime. Setup cancellation retains partial files for retry; a changed Core
bundle uses a new directory. Removing the app retains user data and runtimes.
The Windows installer's optional cleanup is not a macOS uninstall action.

Build on an Apple Silicon Mac with Node 22.12+ and the checkout's macOS venv:

```sh
cd desktop
npm ci
npm run stage:mac -- --core-ref HEAD
# Change to the absolute stage directory printed above, then:
npm ci
npm run make:mac
```

Use a clean checkout of the intended release commit: `HEAD` selects that Core
revision, while the Desktop shell comes from the working tree. Staging shares
the tracked-file allowlist used by Windows, excludes internal
documents and Git state, and generates the native icon with macOS `sips` and
`iconutil`. Build stages live under `desktop/dist/artifacts/`. The final DMG is
copied to `desktop/dist/release/<stage-name>/`; the stage's `out.noindex/` keeps
intermediate app copies out of Spotlight results. The current build uses
electron-builder 26's [macOS signing options](https://www.electron.build/v26/docs/mac/).

The Desktop package workflow builds on native `macos-15` arm64 and
`windows-2025` x64 runners. It
compares the complete staged Core payload to the formal tag, inspects the app
and mounted DMG, and records native smoke results with the artifact. Automated
checks do not replace Finder, Gatekeeper, IME or installer-upgrade acceptance.
The workflow pins its own `CORE_REF` and `CORE_COMMIT`; update that pair before
using it to package a newer Core release.

For isolated verification, run `npm test`, `npm run smoke:capture`, the Python
bootstrap/runtime/backend tests, and `test/browser-storage-smoke.cjs` with the
checkout Electron executable. Set separate `STANDTERM_AGENT_RUNTIME_DIR` and
`STANDTERM_SESSION_RECOVERY_STORE` paths for smoke runs. Use a canonical macOS
temporary root, for example `TMPDIR=/private/tmp`, for the complete Core suite.
`test/macos-setup-integration.cjs`, launched by checkout Electron with the prepared
venv Python and stage path as arguments, exercises the real first-run progress
window and bootstrap in a disposable runtime. Its setup choice is scripted.
Smoke camera/microphone denial probes use synthetic media devices, keeping them
independent of the operator's physical audio/video hardware; permission checks
remain enabled. Real device/OS permission behavior still needs manual acceptance.

## Advanced Core source and recovery

Packaged Desktop builds expose **Help > Core source (Advanced)...** after you turn on
**Help > Show developer items**. It also stays visible while Git Core is in use. Bundled Core remains the default. Git mode is optional and
requires an already installed, usable Git in the selected Windows, macOS or WSL
environment. Installing Git on Windows does not satisfy WSL mode. Management and
recovery use the selected base Python; they do not require a working Core or its
venv. Source-run development keeps its existing checkout workflow.

**Enable Git Core** creates one private checkout of
`https://github.com/askac/standterm.git`, branch `main`, and its own Python venv.
**Update Git Core** fetches and fast-forwards that checkout after Desktop has
stopped its owned backend. Updates never stash, reset, clean or overwrite local
changes. Local modifications may run in this advanced mode, but updating a dirty,
diverged, renamed-branch or changed-origin checkout is refused. Interrupted work
is retained for retry or manual repair. There is no background update service or
automatic rollback, and Git never replaces the installed Desktop shell.

Git source files do not match the installation's bundle hashes; enabling Git
waives only that source equality check. Owned-path and interpreter validation,
the setup/backend lifetime lock, private control pipe, authenticated backend
identity, loopback restrictions and renderer sandbox remain active. About and
Diagnostics show the Git commit and local-change status observed at launch.
Changed `requirements.txt` requires dependency preparation before launch; use
**Prepare Git environment** if requirements were edited locally. Dependency
installation can execute code and requires the configured package index.

Before enabling Git, Desktop retains a verified `core.tar.gz` plus manifest from
the currently installed Core. **Restore bundled Core** also creates this snapshot
when needed. The archive is outside the Git checkout and is checked against the
installed manifest, not a mutable Git HEAD. Normal bundled startup continues its
existing hash checks without requiring this cache. An invalid cache is retained
under a separate name and recreated from the verified installed bundle.

Restore reuses a healthy bundled runtime. If it is damaged, Desktop creates a
fresh runtime and venv, then remembers that recovery identity for later launches.
The damaged source, environment and data are retained. Recovery restores Core
files; it does not roll back user data or promise identical dependency versions.
Missing Git never prevents bundled recovery. Missing base Python or damaged
installed application files still require repairing Python or reinstalling
Desktop. Startup or later Core failure opens a native retry/recovery dialog,
independent of the Core web UI.

The runtime base is `%LOCALAPPDATA%\StandTermDesktop` on Windows,
`~/Library/Application Support/StandTermDesktop` on macOS, and
`~/.local/share/standterm-desktop` inside WSL. Git uses `git-core/repo`,
`git-core/tools/<platform-venv>` and `git-core/setup.log`. Recovery uses
`core-recovery/<installed-bundle-id>/`, with `selected.json` identifying a runtime
under `restored/<recovery-id>/`. The shorter runtime path avoids Windows DLL path
limits. These environments are retained by the installer's optional bundled-venv
cleanup. Core source preferences live in the existing Desktop mode profile's
`core-source.json`; Python/distro selection stays in `launcher.json`.

Changing source restarts Desktop and closes terminal sessions after confirmation.
Core authorization and session-recovery files remain local to each source and are
not migrated; switching may require reauthorization. Browser localStorage and
IndexedDB keep their existing per-origin behavior. A changed Desktop version or
bundle ID resets the source to bundled and clears pending Git operations.
Successful Windows installer preparation also resets both, including a same-version
reinstall. Replacing the same version of a macOS app by drag-copy does not reset
its persistent preferences; use **Restore bundled Core** in that case.

## Windows x64 evaluation installer

The installer includes Electron and a SHA-256-manifested snapshot of the public
Core runtime files. It does not include Python, a venv, credentials, profiles,
developer checkouts, unpublished rescue tools or Git history. End users do not
need Node.js, npm or Git. The 0.3.0 NSIS assisted installer lets the user select
**Windows only**, **Windows + WSL**, or **WSL only**. It creates only the selected
shortcuts on the Desktop and Start menu, with independent backend modes:

| Shortcut | Core environment | Prerequisite |
| --- | --- | --- |
| StandTerm Desktop | Native Windows (`--backend=windows`) | Installed 64-bit Windows Python 3.10+ with venv/ensurepip |
| StandTerm Desktop (WSL) | Selected WSL distribution (`--backend=wsl`) | Existing WSL distribution with Python 3.10+ and venv/ensurepip |

Windows mode probes installed `python.exe` paths or offers manual selection.
It does not launch Microsoft Store aliases or `py.exe` to install Python.
Installing Windows Python does not satisfy WSL mode. For Ubuntu/Debian, the
user can run `sudo apt install python3 python3-venv` in WSL. StandTerm explains
these prerequisites but never runs sudo, installs Python or provisions WSL.
Neither mode silently falls back to the other when a prerequisite is missing.

After a WSL distribution upgrade, its registered name may still contain the old
Ubuntu version; keep using the name reported by `wsl.exe --list --quiet`.
A system Python minor-version change can invalidate existing venvs. Desktop
checks dependency imports before launch and offers setup when they fail; use
**Restore bundled Core** if recovery is needed. Source-run venvs are separate
from these managed runtimes and may also need rebuilding.

During installation (before the successful Finish page):

1. Locate Windows Python or select an existing WSL distribution, depending on
   the shortcut used.
2. Explicitly approve copying Core, creating a private venv and downloading and
   installing Python dependencies. Package installation can execute code.
3. Wait for copy, venv, dependency installation and verification stages.
4. For Windows + WSL, finish both environments before publishing shortcuts.

The Electron interface always runs on Windows. WSL mode executes the prepared
Core and venv inside the selected distribution, not under `/mnt/c`. The Windows
application directory retains the bundled source snapshot used to prepare either
environment. Both-mode installation creates two separate runtime environments;
it does not make a Windows shell run inside WSL.

Core and its venv live outside the Electron installation directory:

- Windows: `%LOCALAPPDATA%\StandTermDesktop\runtimes\<bundle-sha256>\`,
  with `tools\.venv_win\Scripts\python.exe`.
- WSL: `~/.local/share/standterm-desktop/runtimes/<bundle-sha256>/`,
  with `tools/.venv_wsl/bin/python` inside the selected distribution.

Later launches verify Core hashes and imports and reuse that runtime, without running
pip again. A changed bundled Core gets a separate runtime and a new installation
confirmation; existing runtimes are not deleted or Git-updated. Python
dependencies currently resolve from the bundled `requirements.txt` on first
installation; the complete dependency set is not yet release-locked.

Failed setup leaves its managed files and `setup.log` for diagnosis/retry.
Closing setup or quitting during preparation asks for confirmation, defaulting
to **Keep preparing**. Minimizing continues setup. Confirmed cancellation keeps
the progress window open until its owned installation process tree stops: a
Windows Job Object or a POSIX process group with bounded TERM/KILL cleanup.
The indeterminate progress indicator is not a completion percentage.
Modified Core files or
unrelated directories are not overwritten. Only the selected Python path or
distro is saved to `%APPDATA%\StandTermDesktopEvaluation\<windows|wsl>\launcher.json`;
no secrets are stored there. Removing that mode's preferences file while Desktop
is closed resets its selection. The WSL-only 0.1.0 distro preference is imported
when available; no browser credentials are migrated. Each mode has an independent
profile and single-instance lock, so both can run together.

NSIS installs per user without requesting elevation and provides an uninstall
entry. It does not auto-launch a default backend when installation finishes.
Shortcut creation/update completes before the installer helper exits.
Only shortcuts with matching owned targets and arguments are updated or removed;
unrelated launchers are preserved. Existing per-mode launcher preferences retain
their `StandTermDesktopEvaluation` profile path. The new executable is
`StandTermDesktop.exe`; the NSIS application identity is `org.standterm.desktop`.
This evaluation is **unsigned**; publisher trust/SmartScreen acceptance is not
yet production-qualified. Save work and quit Desktop, including tray windows,
before changing or removing the installation. Setup refuses to terminate running
Desktop processes. Updates are never installed automatically, and silent installation
is unsupported because environment selection/consent is required.

The setup helper holds a Windows process handle to the owning installer. Loss of
that installer cancels preparation; loss of the helper closes the bootstrap pipe
and stops its owned dependency-installation children. Failure/cancellation retains
application files and partial environments for a retry; it is not a rollback of
already completed work. The installer does not report successful completion.
Normal launch still offers preparation if a selected runtime was later removed.

### Migrating the 0.1.x / 0.2.x Squirrel evaluation

The NSIS candidate refuses installation while the old Squirrel registration,
running process or an `app-*\StandTermDesktopEvaluation.exe` remains under
`%LOCALAPPDATA%\StandTermDesktopEvaluation`. Since 0.3.1, residual `Update.exe`,
`.dead` and version folders without the application executable do not block
installation and are left untouched. Quit the old
Desktop and manually uninstall its interface through Windows Settings first;
retain environments and launcher settings, then run the new installer. No old
uninstall command is executed automatically, and no Git checkout is migrated.
If the old entry is gone but legacy files remain, inspect them before removing
anything. Do not use a live installation as an isolated lifecycle test.

### Runtime migration and cleanup (Windows and WSL)

The installer checks **Clean artifacts** by default. It prepares every selected
mode, migrates compatible data from that mode's last installed/started bundled
runtime, verifies the copy, and then removes older idle runtimes. Unchecking the
option still migrates data and persists the choice; later launches also retain
older environments. Normal launch retries permitted cleanup after Desktop has
verified its owned backend and loaded the Core page.

Migration uses an explicit bundle identity, never directory timestamps or the
first nonempty authorization directory. The first upgrade can use the existing
mode profile's bundled Core identity. Browser authorizations and version 1
session recovery credentials are checked against the supported data schema.
Missing/empty authorization data remains empty; historical grants are never
merged. Process-specific pairing requests are not migrated. Unknown schemas,
malformed credentials, conflicting destination data or a busy predecessor stop
migration and preserve the source. Atomic receipts support interrupted retries,
and cleanup rechecks source data before removing the predecessor.

Cleanup removes reproducible venvs and unchanged Core files. A saved manifest,
or a reconstructed manifest matching an older bundle's digest, identifies Core
files. Remaining historical data, certificates and modified/unlisted files are
moved to `retained-data/` for manual recovery, not activated as new credentials.
This directory contains retained data, not copies of complete environments.
Git workspaces, restored Core directories, other recovery archives, other WSL
distributions and macOS are unchanged. Source checkouts never trigger cleanup.

New runtimes use stable locks under `runtime-locks/`, outside disposable runtime
directories. An atomic rename and durable `retirement-records/` entry make
partial removal retryable without touching a recreated original path. Busy,
unowned, linked or pre-lease environments are retained. Windows runtimes made
by older versions may retain a minimal lock stub when the old in-directory lock
prevents renaming; their verified payloads are still reclaimed. The tiny stable
lock files are intentionally never removed. Restarting an older installer can
rebuild its pruned dependencies.

### Optional uninstall environment cleanup

Uninstall **retains environments by default**. An unchecked optional component
can move verified, idle venvs to a recoverable folder. Internal NSIS upgrades and
silent uninstall never select that cleanup. Core files, launcher settings,
captures, system Python, WSL distributions and other projects are never cleanup
targets. Only Windows and the currently configured WSL distribution are checked;
unavailable interpreters/distributions and older selections are retained.
Before any move, a read-only inventory lists exact venv paths and the Windows/WSL
distribution context for a second confirmation, defaulting to keeping them.
Only the confirmed runtime IDs can be moved; paths are resolved by the helper
under its fixed managed root. Inventory is capped at 32 runtimes per environment
and a bounded response size; exceeding either limit causes no moves. An interrupted
or unconfirmed result is reported as unknown, never as proof of retention.

New managed environments opt into a versioned lifetime-lease protocol. Setup,
backend lifetime, probes and cleanup use the same exclusive lock. A busy or
legacy runtime, invalid owner marker, directory link/junction, open Windows file
or unavailable cleanup interpreter causes retention, not forced removal. The
helper never removes the venv from which that helper itself is running.

Recovery locations:

- Windows: `%LOCALAPPDATA%\StandTermDesktop\venv-recovery\<unique-id>\`.
- WSL: `~/.local/share/standterm-desktop/venv-recovery/<unique-id>/`.

Each contains the detached `.venv_win` or `.venv_wsl` and `restore.json` recording
its original path. **This detaches the environment; disk space is not freed.**
To restore it, quit that Desktop mode and move the venv back to the recorded path
only if the destination is absent. Do not merge it with a newly created venv.
Permanent disposal of recovery files is a separate, explicit user action.

### Build on Windows

For a checked local build, use Windows x64 Node.js 22.12+, Git and 7-Zip
in Program Files or on PATH. From a clean checkout, pass the Core release
tag and, when different, the pinned Core source revision. For example,
Desktop 0.5.8-dev includes the WSL fix after Core 2.18.0:

```powershell
node desktop/build-windows.cjs v2.18.0 2ceef5db06597a9b2e31d4c1452583f30cd89cc5
```

The script creates a fresh stage, checks the Core source, installs the locked
build tools and builds without publishing. It rejects Python cache directories
and bytecode in the staged bundle, extracted NSIS application and app.asar.
Only after package inspection succeeds does it copy the installer and update
files into `desktop/dist/release/<stage-name>/`. Run setup tests on separate
copies after packaging. A checked build still needs runtime and installation tests.

For manual development builds, the lower-level steps below skip the final
installer check:

```powershell
node desktop/stage-windows.cjs --core-ref v2.13.0
# Change to the exact desktop/dist/artifacts/windows-build-* path printed above.
cd <printed-build-directory>
npm ci
npm run make:win
```

The staging script creates a new directory each time. `--core-ref` selects Core
files and bytes from that Git revision; the Desktop shell comes from the current
checkout. Verify a release stage with `node desktop/test/core-release-inspect.cjs
<stage> v2.13.0`, then inspect the actual package with `test/package-inspect.cjs`.
Without `--core-ref`, staging uses tracked working-tree Core files for development
snapshots; these are not a claim that changes are already a release. Build staging never copies
the development venv or `node_modules`. The new directory gets Windows build
dependencies; the source checkout's Linux/WSLg `node_modules` is untouched.

The `StandTerm-Desktop-0.5.1-2.13.0-win32-x64-Setup.exe` is copied to
`desktop/dist/release/<stage-name>/` after packaging. Build stages, dependencies,
logs and test evidence belong under `desktop/dist/artifacts/`; the unpacked
application remains in the stage's `out/win-unpacked/`. Each stage has its own
release directory so builds with the same version do not overwrite each other. Packaging uses
[electron-builder's assisted NSIS target](https://www.electron.build/nsis.html),
with pinned build dependencies and scoped custom installer hooks. Squirrel
packages and `RELEASES` metadata from older evaluations are not NSIS updates.

## Launcher role and remaining integration

Electron is a peer of the batch/shell shortcuts: another launcher/client for
the same Core, not a separate Core implementation. The existing source-run
prototype below still owns its backend. On first launch it requests an automatic
loopback port and remembers it only after authenticated instance verification.
Later launches reuse it. An occupied saved port prompts **Cancel**, **Use once**,
or **Use and remember**; the last choice is saved only after successful startup.
No fixed first-run port is reserved, and no existing service is stopped or reused.
Failed/canceled startup does not change the saved port. A settings-write failure
warns but allows the current launch to continue.
Since 0.3.3, Windows/WSL mode also probes the Windows loopback port. This detects
Windows-reserved ranges and host-side conflicts that Linux binding cannot see.
An unavailable saved port offers a verified replacement with the same three
choices. Automatic candidates rejected by Windows are stopped and retried (at
most 20 host failures); Core's existing candidate exclusions remain in force.
An already-created WSL relay is accepted only after authenticated instance
verification. No Windows reservation, firewall rule or WSL configuration is changed.
Intentional candidate shutdown does not display an unexpected-backend-exit error.
Core's shared selection policy uses `49152–65535`, excludes its built-in fixed-use
list and the backend OS services file's TCP entries before attempting a bind,
and tries at most 20 candidates. The list and source dates are maintained in
`server_startup.py`; no online registry lookup is needed. An unreadable services
file emits a Python warning and falls back to the range plus built-in exclusions.
Windows Core reads Windows services; WSL Core reads its distribution's services.
This does not promise availability on the Windows forwarding side of WSL:
authenticated instance verification must still succeed there.

- Core shortcuts store their port in `tools/launcher-settings.json`. Desktop
  shares Core's bind/conflict helpers but stores only `{version, port}` in
  `port-windows.json` or `port-wsl.json` under its own user-data directory, outside
  the versioned managed Core. Port preferences contain no tokens. Packaged modes
  have separate profiles; neither reads or modifies the Core shortcut setting.
- Both Windows shortcuts use one Electron application with explicit mode flags.
  The WSL shortcut selects a user-approved distro. Detecting WSL does not
  authorize provisioning it.
- Verify both runtime identity and authentication before attaching to an
  existing Core. An occupied port must not silently switch Windows/WSL modes.
- Keep Git updates for source-managed Core checkouts. A packaged distribution
  should update its managed Electron/Core/Python dependencies as a compatible
  set, without running Git updates in a separately managed checkout.
- Restart or replace a running Core only with explicit operator approval;
  active terminals and file transfers must not be interrupted automatically.

## Run

Prepare the normal platform Python venv with the repository launcher first.
After a requirements change, rerun it with `--force`. Stop that launcher when
finished preparing it. The desktop process starts its own backend on an
remembered loopback port (automatically selected on first launch); it does not attach to an
existing browser instance. Automated smoke runs use disposable random ports and
isolated profiles, without reading or writing the operator's port preference.
They exercise the real port startup workflow. In smoke mode only,
`STANDTERM_DESKTOP_TEST_PORT` seeds the disposable profile with an unavailable
port, automatically approves its replacement and asserts that it is verified
and remembered. It never changes the installed launcher's preference.

Install Node.js 22.12+ (prefer a supported LTS runtime), then run from `desktop/`:

```sh
npm ci
npm start
```

The default Python paths are `tools/.venv/Scripts/python.exe` on Windows,
`tools/.venv_macos/bin/python` on macOS, `tools/.venv_linux/bin/python` on Linux,
and `tools/.venv_wsl/bin/python` when running Electron inside WSLg. Set
`STANDTERM_DESKTOP_PYTHON` to an explicit prepared venv executable if needed.
Source-run mode never installs Python packages. Packaged first-run setup uses
the separate, explicitly approved managed runtime described above.

For a Windows-native window with a WSL backend, use Windows PowerShell and a
Windows Node.js installation:

```powershell
$env:STANDTERM_DESKTOP_WSL_DISTRO = 'Ubuntu'
$env:STANDTERM_DESKTOP_WSL_REPO = '/mnt/d/workspace/github/standterm'
cd D:\workspace\github\standterm\desktop
npm ci
npm start -- --backend=wsl
```

Optional `STANDTERM_DESKTOP_WSL_PYTHON` selects the Linux venv executable.
Windows-to-WSL localhost forwarding must work. Failure produces an error; the
prototype does not fall back to binding a LAN address. `node_modules` contains
platform-specific Electron binaries: run `npm ci` again when switching the same
checkout between Windows and WSL/Linux.

For the local evaluation prepared on 2026-09-07,
`desktop/dist/artifacts/StandTerm WSL Evaluation.cmd` launches the extracted Windows
Electron runtime with the `Ubuntu-24.04.1` repository venv. This machine-specific
launcher and the downloaded binaries are ignored build artifacts. They do not
depend on `/tmp`. The source-run instructions above reproduce the application
on another machine.

## Window and backend lifetime

- A second launch focuses the existing app in the same packaged backend mode.
- With a supported system tray, closing the window hides it and keeps the
  backend and connections alive. Use the tray's **Open StandTerm** to return.
  Windows shows one tray notice per run the first time this happens.
- **Quit StandTerm** or Ctrl/Cmd+Q ends the owned backend and terminal bridges.
  It asks first while Core reports open terminals, including Browser Access ones.
- Without a usable tray, closing the window quits the app with the same prompt.
- A parent crash closes the control pipe; the Python process detects EOF and
  cleans up its bridges. Browser-window reload can reattach while the parent
  remains alive. This prototype does not preserve sessions across app exit.

Desktop uses a persistent browser partition per backend mode (Windows or WSL).
At the same origin, preferences, saved SSH profiles, browser identity and
browser-owned SSH keys survive a full app exit, using Core's existing
localStorage/IndexedDB schemas. SSH private keys remain non-extractable
CryptoKeys; Desktop does not export them to Python, JSON or a new key store.
Chromium profile files still require normal OS-account protection;
non-extractability is an API restriction, not protection against account malware.

As in Core, a changed host or port is a different origin with separate settings
and keys. Settings export/import can move supported preferences and profiles,
but excludes keys and credentials. There is no automatic cross-origin key
migration or import from Chrome/Edge. Windows and WSL profiles are separate.
Data discarded by older memory-only Desktop versions cannot be recovered.
Smoke tests continue to use disposable, memory-only partitions.

The Agent panel keeps action approvals directly below its header. Long transfer
paths and command details scroll independently of the fixed Approve / Reject /
Pause controls; the remaining agent settings have their own scroll area. The
panel is bounded by the viewport, including after dragging or resizing. This
layout is shared with Core Web and does not change approval policy or payloads.

## Capture (desktop-only add-on)

Use the direct capture buttons in the Desktop toolbar. Capture shortcuts are
also available under **View**; there is no separate Capture dropdown:

- **Copy screenshot to clipboard** (Ctrl/Cmd+Alt+S): PNG to the OS clipboard.
- **Save screenshot (PNG)**: save directly to the configured screenshot folder.
- **Start recording (WebM, no audio)**: record directly to the configured recording folder.
- **Pause / resume recording**: suspend capture without finishing the file.
- **Stop and save recording** (Ctrl/Cmd+Alt+R): finalize the silent WebM.

Capture includes the visible StandTerm page, including any open in-page panels
and terminal text. It does not capture other applications, OS window decorations,
native dialogs, detached PiP windows, off-screen scrollback, microphone or system
audio. Review visible secrets before sharing a capture. Switching StandTerm tabs
while recording records the newly visible tab as well.

The native title and Desktop toolbar show recording status and elapsed active
recording time. The stop button remains available while paused. Closing
or quitting asks whether to keep the window open or stop and save. If saving
fails or its result cannot be confirmed, Desktop cancels that close/quit,
keeps the window open and shows an error dialog with the original error and
available unfinished-file and requested-destination paths. Dismissing the error
does not retry saving; a later explicit close/quit is allowed once recording is
inactive. Hiding, minimizing,
reloading or entering fullscreen stops and saves automatically, because hidden
pages can stop producing frames or hide the indicator. Leave fullscreen before
starting a recording; maximizing is supported.

Recording uses Chromium's available WebM codec (VP8 preferred, VP9/WebM fallback),
with a requested 30 fps and 4 Mbps video rate. Actual frame rate/bitrate depend on
the platform and content. Chunks are written to a `.partial` file beside the
chosen destination, not buffered as a whole video. The renderer queue is limited
to 32 MiB and each chunk to 8 MiB; a slow writer or encoder error stops recording
and reports the retained partial file. A partial/crash-interrupted WebM may not
be playable. There is no automatic retry or deletion of partial output.
Streaming WebM can begin with a brief black frame, and duration/seeking support
varies between players because this prototype does not rewrite container indexes.

Successful output is published without overwriting existing files or copying the
video a second time. This currently requires a filesystem with hard-link support
(for example NTFS or ext4); choose a local supported drive rather than FAT/exFAT.
If publication fails, the error reports the retained partial file. If publication
succeeds but removing the partial link fails, both paths may exist; a requested
destination in an error does not imply a confirmed save. Unix files
are created with mode `0600`; Windows access follows the destination directory's
ACL. Screenshot files use the same no-overwrite publication policy.

The first save uses a native folder chooser, initially suggesting Downloads.
Canceling does not save a file or start a recording. The chosen folder is shared
by PNG and WebM until customized in **StandTerm > Capture Settings...**. Folder
preferences persist in `capture-settings.json` in Desktop's user-data directory,
independent of backend origins/ports; settings contain paths only, no credentials.
Captures use timestamped, randomized filenames. An unavailable folder prompts for
a replacement rather than silently changing destinations. With Windows Electron + WSL Core,
captures and clipboard belong to **Windows**, not the WSL filesystem/clipboard.
Format, folder dialogs and clipboard behavior stay entirely in `desktop/`; Core,
browser UI and external agents gain no capture API or filesystem authority.

Video runs in a separate app-owned, sandboxed local recorder page with no backend
cookies, Node access, preload or IPC bridge. A one-use main-process grant selects
only the existing StandTerm main frame; it never enumerates desktop windows or
grants camera/microphone access. The terminal page cannot initiate capture.

## Desktop menus and shared terminal toolbar

The icons beside **Copy / Paste** switch between **Full** (active tab),
**Vert.** (all tabs side by side) and **Horz.** (all tabs stacked).
Split buttons require at least two tabs in the main window. Closing or moving
tabs out until fewer than two remain returns to Full automatically.
Drag the dividers to resize panes, or focus a divider and use the arrow keys.
Each pane shows its tab name and ID, highlights the input target, and provides
common terminal actions. One **⋯** menu in the main tab row holds additional
actions and identifies the active tab they apply to. Narrow panes use this same
menu; visible pane buttons are omitted from it. Switching tabs closes the menu.
Settings and Transfer Queue stay in the main tab row. Pause Agent stays directly
accessible on each eligible pane.
Floating tabs stay in their own windows until returned.

In the main tab bar's **⋯** menu, disable **Automatically fit terminal width**
to retain each pane's current column count and scroll horizontally. Rows still
follow pane height. The width preference is saved; layout starts in Full on a
new page. Layout switching is currently exposed only by Desktop.

`tests/terminal_layout_browser_smoke.py` checks both split directions, live shell
input targeting, fixed columns, narrow menus, tab lifecycle and floating windows.

Core and Web use the same persistent tab row: adjacent New Tab, an independently
reachable Pause Agent button, and right-aligned Agent Panel, Files, Settings and
More actions. Close all terminal tabs retains confirmation; the last terminal's
individual close button is hidden. Main-toolbar Pause always targets the main
active terminal; Panel and PiP Pause target their own terminal.

Desktop adds Settings, tab actions, Files and Agent controls to native menus.
Terminal-scoped commands require the main window to be focused and recheck Core's
typed action availability and terminal ID at invocation. Core reloads and older
Core versions without the action interface disable those commands. Query-string
flags never grant native capabilities.

**StandTerm > Browser Access** offers Open in browser, Copy browser authorization
URL, Copy access URL and Copy access token. Token/URL copies are sensitive and
requested on demand from the authenticated Core session, never copied from its
session cookie. Authorizing another browser requires confirmation and the existing
launcher-authorized endpoint; the launcher credential stays only in the main
process. The link contains an access token as well as a one-time authorization
grant, so the entire URL must not be described as short-lived. These actions do
not relax the separate external-link opener's loopback restrictions. Diagnostics
and Agent connection info remain credential-free.

The Desktop toolbar is a bundled local page, separate from the authenticated Core
WebContentsView. Only the toolbar has a narrowly scoped preload; its private
session has no backend cookies, no network access, and no camera/microphone grants.
IPC validates the exact sender and main frame, and accepts only fixed menu/edit/capture
actions. Core and floating windows remain sandboxed with no Node or preload.
Windows/Linux place Copy/Paste immediately after the menu buttons, separate from
right-aligned capture controls. macOS retains its system application menu and
places Copy/Paste after the title in the window's Desktop toolbar. Menu labels are
not selectable; terminal text, text fields and status notices remain selectable.

**Copy selected text** uses native Copy, never the terminal Ctrl+C interrupt.
Core's copy buttons may write sanitized clipboard content only from the focused,
visible main Core page at the owned backend origin. This does not grant clipboard
reads, child-frame access, or access to other windows sharing the session.
**Paste clipboard text** restores the Core editing target and uses native Paste;
text fields keep normal editing behavior. Windows/Linux Ctrl+V remains the terminal
control code; use Ctrl+Shift+V for keyboard paste (Cmd+V on macOS).
Terminal paste events are reviewed before xterm normalizes line endings, including
two-line text. Cancel sends nothing; approval sends once to the captured terminal,
preserving xterm's native bracketed-paste and line-ending behavior.

The main terminal's custom right-click **Paste** requires a one-time native Paste
confirmation in Desktop. Clipboard-read permission remains denied: only an explicit
confirmation reads text once in the main process and passes it into Core's existing
paste review. A changed tab, focus, modal, disconnected terminal or reloaded document
cancels delivery. Background web clipboard requests do not gain access. Floating
windows do not receive this main-window fallback; use native keyboard paste there.
Use the toolbar Paste button to avoid the extra clipboard-access confirmation;
multi-line/large terminal text still requires review. Native clipboard tests use
fixtures, not the operator's clipboard; real clipboard and Mac acceptance remain manual.

Toolbar SVG artwork is original StandTerm geometric artwork under the project
license. No third-party icon paths, icon package, web font or remote image is used.
Transient toolbar messages use a blue-gray bordered status area, distinct from
menu buttons. Normal notices fade after five seconds; red error notices remain
for ten seconds. The reserved space prevents controls from shifting. Long text
is truncated with the full message available on hover, and reduced-motion
preferences disable the fade animation. Recording updates do not replay old
messages. This shared renderer behavior leaves the macOS system menu unchanged.

The toolbar change is a local evaluation snapshot, not the published 0.4.3 release. Source validation
covers Windows Electron with both native Windows and WSL Core, native menu target guards, browser access,
compact layout, PNG/clipboard and decodable silent WebM with pause/resume. The Core
browser suite includes a regression for main-toolbar Pause with a different Agent
Panel target. WSLg floating/capture checks run, but its window manager can refuse
automated main-window activation; the focus-sensitive smoke remains unqualified
there rather than bypassing the guard. Native macOS toolbar placement, Retina
rendering, menu focus and folder dialogs still require a Mac acceptance run.
The final Windows and Windows-with-WSL source runs passed screenshot and video
checks, as did the packaged Windows-with-WSL run. The native Windows packaged smoke
still intermittently fails its Core preview with Chromium `UnknownVizError`; its
native cause is not established and this remains an evaluation limitation.
Separately, the WSL test's stale download timer and unintended native browser
prompt were corrected; those test dialogs could interrupt subsequent checks.
Screenshot requests now have a bounded timeout and record only window
dimensions and visibility/focus flags on failure, never image or terminal content.
Recording elapsed time is shown in the toolbar; it freezes while paused and
excludes paused intervals after resuming. Both the timer logic and real toolbar
display are covered by tests.

## Agent prompts and bundled Core

Use Core's **Agent Info for Current Tab** to copy an agent prompt. The Desktop
**Agent** menu retains **Show / hide Agent Panel**, **Pause Agent for current
terminal**, and **Getting started...**. Desktop does not generate another set of
AgentInfo URLs or prompts.

1. Select the tab where the agent runs. In Agent Panel, enable access and choose
   permissions for each tab it may operate.
2. For an SSH agent, start **Agent Tunnel** on its SSH tab. Agent Info appears
   only after setup succeeds. For a local agent, mint a token in Agent Panel.
3. Open **Agent Info for Current Tab**, choose **Copy Prompt**, and paste it into
   the agent with the intended task. Follow the environment identified there.

Skills do not need to be installed first. The prompt leads to the active Core's
bundled skills and helpers. For persistent skill installation, ask the agent to
follow the `skills[*].install_prompt_path` instructions reported by Agent Info,
preserving references and any customized skills. Copying a prompt does not grant
terminal access or approve transfers. The advanced Git Core mode needs a Core
version that supports current-tab Agent Info; an older checkout does not gain
these controls from the Desktop shell.

Core staging includes the published runtime, static assets, launch/install
scripts, README, public documentation, skill prompts/references and support
helpers. Only Git-tracked release inputs are selected; developer venvs, private
handoffs, profiles, credentials and unpublished rescue tools are not included.
`core-files.cjs` checks required inputs and relative skill links before and after
staging. The extracted-package inspector repeats the checks alongside manifest
hash verification, so missing skill documents or helpers fail packaging checks.
The Agent menu and expanded Core payload require a new installer build; existing
0.4.1 installers do not gain them automatically.

## Authentication and security boundary

**StandTerm > About StandTerm Desktop** lists Desktop and the running Core
versions separately, plus Python, Electron, Chromium, Node.js, platform and the
managed Core bundle SHA-256 identity when available. The same Core details are
in Diagnostics. Core reports its version from `core_version.py`, independently
of the Electron package version. Source checkouts have no managed build identity;
older backends that omit version metadata show Unknown, never an inferred Git
tag. The current source pairing is Desktop 0.5.1 / Core 2.13.0. The Core source
release does not publish or qualify Desktop installers. The Agent menu and
expanded Core payload postdate the
published 0.4.1 installer and the earlier macOS 0.4.2 candidate; they require a
new build. The integrated macOS candidate retains native setup, login shells
and arm64 DMG packaging alongside these additions.

### Help menu

- **Check for updates…** asks GitHub for the published releases once. A newer
  Desktop, or the same Desktop with a newer Core, offers its release page.
  StandTerm never downloads or installs it.
- **Check for updates daily** is off by default. When on, Desktop checks after
  startup and at most once every 24 hours. A new version is announced once in the
  toolbar; a dot stays on **Help** until you update. Failed checks stay silent.
- **Open diagnostics log folder** is always available.
- **Show developer items** is off by default. It adds the items below, **Core
  source**, and the raw access URL and token under **Browser access**. The choice is
  saved per backend mode.
- **Web window (experimental)** is a developer item and off by default. See
  [Experimental web window](#experimental-web-window).
- **About** shows the versions. **Copy details** copies the full build information
  for a bug report.

The update request carries no cookie, version or identifier. It uses the system
proxy and a separate temporary session.

With developer items on, **Help** shows the actual backend URL (IP and port),
backend mode, Desktop version and web-settings storage mode. The log folder opens
the current mode's diagnostics without exposing an access-token URL.
Startup records use a fixed field/event allowlist: port checks, verification
attempts, elapsed times and typed errors. Raw backend output, page console data,
terminal content and authentication/SSH credentials are never collected. Logs
rotate at 256 KiB and retain one previous file; write failure does not stop Core.
Startup error dialogs include the diagnostic file location even if no terminal
window could be opened.
Handshake failures add a `backend_control_failed` event before HTTP verification:
`reason` identifies invalid JSON, rejected metadata, a port mismatch or oversized
output; `field` identifies the rejected field when applicable. `bufferBytes`,
`containsNul` and `utf8Bom` help identify stdout contamination or encoding issues
without recording the response or token values. The error dialog also shows the
reason and field. A later `backend_exit` with `expected: true` can be cleanup
after this failure; inspect the preceding control event first.

**Help > Status and recent events...** opens an isolated,
read-only page with the actual URL, backend mode/process state, Electron /
Chromium / Node versions, profile and port-settings paths, and up to 200 typed
events from this run. Use its **View > Refresh** (Ctrl/Cmd+R) to take another
snapshot. It has a separate temporary session, no backend cookies, no scripts,
no Node/preload bridge and no network access. Paths may identify your OS account;
review the page before sharing. Previous-run logs remain in the log folder.

**Copy backend URL** copies the current Core origin for diagnostics. It is
available in the Help menu and the diagnostic window's View menu.
For agent setup, use Core's **Agent Info for Current Tab** and **Copy Prompt**;
Diagnostics does not provide a separate AgentInfo copy action.

**Help > Developer Tools...** requires explicit confirmation each time.
Use the Console or Sources snippets for trusted frontend JavaScript diagnostics
without rebuilding or reinstalling. It does not load external main-process
plugins, patch the packaged backend, open a remote debugging port or grant Node
access to the terminal page. Console code can still operate the authenticated
UI, so do not paste untrusted snippets. Tools are closed by default.

The saved port normally keeps the browser origin stable across launches.
Changing the port, including accepting a replacement after a conflict, changes
the origin just as it does in Core. Check the displayed URL if settings appear
missing; the previous origin's data is not deleted by a port change.

The Python runner binds `127.0.0.1` before returning a bounded JSON handshake on
a private stdout pipe. Normal logs use stderr. Electron checks the returned
instance ID through the authenticated launcher status endpoint before placing
the session credential in an HttpOnly, SameSite=Strict cookie. Before installing
the fresh credential, Desktop clears cookies, HTTP authentication, service
workers and Cache Storage while preserving Core's localStorage and IndexedDB.
It repeats authentication cleanup on shutdown, including the shutdown error
path; next startup also handles stale cookies left by a crash. A persistent
profile may write a cookie to disk during a run, so this is not a promise that
credentials never touch disk. HTTP cache is disabled. The desktop bootstrap
does not pass authentication secrets through
URLs, arguments, environment variables or renderer JavaScript. The existing
user-requested **Show/Copy Access URL** action remains available. Explicit native
**Browser Access** actions can copy sensitive access information or open an
authorization URL in the OS browser after confirmation; this is separate from
the credential-free Desktop startup URL. Other clients still need normal
StandTerm authentication. External-agent discovery files retain their existing
permission model and are separate from desktop-login credentials.

The owned Desktop login lasts until its backend process exits; it does not use
Core's 12-hour browser idle deadline or ask for a token after a long sleep.
Page reloads and renewal keep its HttpOnly cookie session-only. Closing Desktop
invalidates that process's login, and a new process rejects the old cookie.
This does not disable authentication for other browsers, prolong External Agent
tokens, bypass minting, or change human-input and per-copy approval gates.
An older user-selected Git Core without this Desktop-session capability retains
its original expiry behavior; select an updated Core to obtain this policy.

The authenticated Core UI has Node integration disabled, context isolation, renderer sandboxing
and web security enabled, and no preload or IPC bridge. Network requests are
limited to the owned loopback HTTP/WebSocket origin and local data/blob images.
Other navigation, arbitrary page-created child windows, webviews and device permissions are denied.
There is no certificate-error bypass.

Desktop skips the in-page link preview because external embedding is blocked.
HTTP(S) links opened from the terminal, its context menu or Terminal PiP go
straight to a native destination confirmation, defaulting to Cancel, before
handing the canonical URL to the OS default browser. A refused address, such as
a loopback link, shows a toolbar notice instead.
Windows Electron + WSL therefore opens the Windows browser. Its login/cookies
are separate; Desktop does not append its access token or transfer credentials.
The URL itself can contain private information, so review it before approval.
Non-HTTP(S), credential-bearing URLs, loopback links and POST popups are rejected;
pending confirmations are coalesced and owner lifetime is checked again after
approval. Owned Files download tickets retain their existing download path.
Completed Files downloads show the saved file name in the toolbar for ten seconds
with a **Show in folder** button. If StandTerm is in the background, the latest
result appears when its window is active again. The folder belongs to the Desktop
computer, including when Core runs in WSL or the source is an SSH host. Cancelled
downloads do not show a notice; interrupted downloads open a dialog with a retry hint.
An OS browser-launch failure displays an error. Normal Web preview/popup behavior
is unchanged. This follows the restrictive handling required by
[Electron's external-link security guidance](https://www.electronjs.org/docs/latest/tutorial/security#15-do-not-use-shellopenexternal-with-untrusted-content).

### Experimental web window

With **Help > Show developer items** and **Web window (experimental)** on, the link
confirmation adds **Open in StandTerm**. Core is unchanged; it only asks to open a
link, as it does in any browser. Turning either option off closes the window.

- There is one window. Links that ask for a new window replace the current page.
  The title always starts with the page's address.
- Each window has its own temporary session. Cookies and sign-ins are gone when it
  closes, and it never shares the Core session, token or cookies.
- Pages have no Node, preload or developer tools. Device, location, notification,
  clipboard and other permissions and client certificates are refused.
- Every download asks where to save, and nothing opens by itself. Windows files keep
  the mark that makes the system warn before running a downloaded program. A download
  continues after the window closes, but stops when StandTerm quits.
- Requests to `localhost`, loopback addresses and local files are blocked,
  including those from scripts, redirects and names that resolve to this computer.
  Devices on your network still open.
- Invalid certificates and HTTP password prompts are not supported. The notice
  offers your browser instead.
- A page on a remote host's `localhost` needs a tunnel and is not supported.

Since 0.3.2, Terminal PiP and Files use one controlled, always-on-top native
floating window in Desktop. The Core launcher advertises this typed capability;
ordinary Web launchers retain browser Document PiP. The blank child inherits the
opener's private session and sandbox, has no Node/preload bridge, rejects navigation
and nested windows, and closes when its opener reloads or exits. Download accepts
only owned-origin Files ticket URLs and uses the private authenticated session;
the normal desktop save dialog handles its destination. Rapid repeated/mixed
open requests are coalesced, and creation failure displays a retry message.
Native Windows Local Shell Files remains unavailable because that backend lacks
the anchored POSIX file-operation primitives; WSL Local Shell and direct SSH use
their existing capability checks. This change does not relax backend file safety.

Evaluation tradeoffs:

- Loopback HTTP assumes the local OS account is trusted. It is not an isolation
  boundary against malware running as that user, administrator or root.
- An XSS in the terminal UI can still use the authenticated backend to perform
  terminal actions. Electron sandboxing does not remove that application-level
  authority. A stricter CSP requires addressing the current inline UI scripts.
- Remote URL previews, arbitrary popups and browser permission-based
  clipboard APIs are restricted in this prototype. Native menu/keyboard
  copy/paste and backend file transfers require platform acceptance testing.
- Platform passkeys are not part of desktop bootstrap. This prototype's IP
  origin intentionally cannot register WebAuthn credentials.
- There is no automatic backend restart, OS login autostart,
  OS keychain integration or automatic updater yet.

Keep Electron patched: it ships Chromium and Node.js, independently of the
user's installed Edge/Chrome. Official support covers the latest three major
release lines. Production packaging also needs separate OS/architecture builds,
macOS signing/notarization and Windows signing/distribution decisions.

## Cross-platform evaluation

| Path | What must be evaluated |
| --- | --- |
| Windows + Windows Python | pywinpty, COM ports, IME, file dialogs, tray |
| Windows + WSL Python | interop, localhost forwarding, pipe EOF and WSL process cleanup |
| macOS + local Python | Intel/Apple Silicon builds, IME, Keychain expectations, Dock/tray |
| Linux / WSLg | Chromium sandbox availability, graphics, clipboard and desktop tray support |

The UI and shell code are shared, but each platform needs its own Python runtime
and Electron binary. WSLg testing is not evidence that Windows-native packaging
or macOS works.

## Checks

```sh
npm test
npm run smoke
npm run smoke:capture
```

Smoke starts a real backend and sandboxed Electron renderer, confirms tokenless
entry, verifies that JavaScript cannot read the cookie or access Node, starts a
local terminal and verifies actual command output, reloads to reattach, and checks unauthenticated access and popup
restrictions. Run it in a desktop session with a functioning Chromium sandbox.
Floating-window regression also checks real child creation, private session and
sandbox inheritance, rapid mixed clicks, denied navigation/nesting, close/restore,
PiP-to-Files transition, reload cleanup and visible failure alerts. Where Local
Files is supported, it browses a synthetic fixture and verifies downloaded binary
bytes without opening a save dialog or another child window. Native dialog and
folder-reveal spies verify the actual saved path without opening Explorer/Finder.

Capture smoke additionally saves a PNG, checks clipboard image packaging without
touching the user's clipboard, records and decodes WebM with a source-page pixel
marker, and checks cancellation, concurrent stop, denied extra media requests,
file collisions, partial-file retention and hide-to-save. Smoke runs use an
isolated Electron user-data directory so they do not attach to a running app.
Generated capture samples are retained under ignored `desktop/dist/artifacts/`; unit-test
scratch files in the OS temporary directory are disposable and reproducible.

`desktop/test/backend_smoke.py`, run through the selected project venv, separately
checks the private handshake, unauthenticated HTTP rejection, process-lifetime
HttpOnly cookies, renewal, stale-cookie rejection by a new process, pipe-EOF
exit, port closure and runtime artifact cleanup. Core's backend smoke simulates
30 days without renewal, checks ordinary browser expiry in the same process,
and verifies that Desktop login does not bypass external-agent minting or expiry.

`desktop/test/bootstrap_smoke.py` checks manifest tampering, traversal/link
rejection, existing-data preservation and retry after dependency failure.
`desktop/test/core_manager_smoke.py` uses local temporary Git repositories for
update/refusal, readiness, archive tampering, recovery selection and cancellation
checks. `test/core-source.test.cjs` covers source routing, installation resets,
pending actions, native recovery choices and confirmed backend termination.
`desktop/test/core_manager_integration.py <stage>` runs through a prepared test
venv, copies its dependencies into disposable runtimes, and checks the staged
installed bridge, real Core authentication, live leases, local Git updates and a
fresh-process recovery launch. It does not download packages or qualify dependency
resolution from an index. The test's recovery preparation uses copied fixture
dependencies; the regular bootstrap lifecycle is covered separately.
`test/core-failure-smoke.cjs`, run with checkout Electron, exercises packaged
startup failure with scripted native dialog choices and an intercepted relaunch.
Its `--capture-cancel` variant verifies that canceling capture shutdown saves no
Core action; `--exit-during-load <test-venv-python> <stage>` stops a real backend
after HTTP verification and page load to check the native recovery path before
Desktop declares itself ready. These tests use isolated profiles and do not
replace native macOS or installer lifecycle acceptance.
`desktop/test/bootstrap-integration.cjs <prepared-platform-venv-python> <staged-bundle>`
creates a fresh test runtime under ignored `desktop/dist/artifacts/`, installs dependencies
and verifies reuse. It requires internet access. Keep its stdin open while setup
runs; parent-pipe EOF is the cancellation signal.

Evaluation on 2026-09-07: Electron 44.2.0 passed the desktop smoke with both a
WSLg Linux window and a Windows-native x64 window using WSL Python, plus a
Windows-native x64 window using a newly created Windows Core venv. The
separate backend smoke also passed. Windows requires a bounded readiness retry
while WSL establishes localhost forwarding for the newly assigned port. WSLg
reported WebGL2 as blocklisted; the existing terminal renderer fallback remained
functional. macOS, tray visibility, IME and broader OS
integration still need separate acceptance tests.

The capture smoke also passed on WSLg and Windows-native Electron with both WSL
and Windows Python. Actual OS clipboard paste, interactive native dialogs, macOS and long
recording endurance still require manual/platform acceptance testing.

`desktop/test/shortcut-smoke.cjs` exercises real Windows `.lnk` creation,
readback, update and removal in redirected temporary folders, without modifying
the user's actual Desktop or Start menu. `desktop/test/windows_job_smoke.py`
checks descendant cleanup after cancellation and forced setup-owner exit.
`desktop/test/runtime_smoke.py` verifies real platform leases and recoverable
cleanup against synthetic temporary environments. `installer.test.cjs` covers
typed requests, both-mode partial failures, parent loss and owned shortcut plans.
These tests do not replace actual installer lifecycle testing. Version 0.3.0
remains an evaluation candidate until all three clean-install modes, Squirrel
migration, NSIS upgrade, actual shortcut launches and optional cleanup/data retention pass in an isolated Windows
account or VM. Do not publish a formal release solely from package smoke results.

References: [Electron security](https://www.electronjs.org/docs/latest/tutorial/security),
[release support](https://www.electronjs.org/docs/latest/tutorial/electron-timelines),
[system tray](https://www.electronjs.org/docs/latest/api/tray).
