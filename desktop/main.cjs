'use strict';

const { app, BrowserWindow, WebContentsView, Menu, Tray, nativeImage, dialog, session, shell, clipboard, screen } = require('electron');
const { spawn } = require('node:child_process');
const http = require('node:http');
const path = require('node:path');
const fs = require('node:fs');
const os = require('node:os');
const { backendCommand, parseHandoff, controlResponseError, CONTROL_RESPONSE_LIMIT,
  allowedRequest, allowedNavigation } = require('./policy.cjs');
const { DesktopCapture } = require('./capture.cjs');
const { preparePackagedBackend, manageCore, focusSetup, cancelSetup, confirmSetupQuit } = require('./setup.cjs');
const { installedStore, coreController } = require('./core-source.cjs');
const { stopOwnedBackend } = require('./backend-stop.cjs');
const { isSquirrelEvent, handleSquirrelEvent } = require('./squirrel-events.cjs');
const { MODES, APP_ID, desktopMode } = require('./desktop-mode.cjs');
const { startWithPort, parsePortConflict, checkHostPort } = require('./port.cjs');
const { installerRequest, runInstaller } = require('./installer.cjs');
const { installFloatingWindows } = require('./floating-windows.cjs');
const { createDiagnostics, diagnosticsItems, agentConnectionInfo, openDeveloperTools } = require('./diagnostics.cjs');
const { agentMenu } = require('./agent-menu.cjs');
const { helpMenu } = require('./help-menu.cjs');
const { createWebBrowser } = require('./web-browser.cjs');
const { browserSessionOptions, resetBrowserAuthentication } = require('./browser-session.cjs');
const { createStatusWindow } = require('./diagnostics-window.cjs');
const { createExternalOpener } = require('./external-links.cjs');
const { createUiCommands } = require('./ui-commands.cjs');
const { installToolbar } = require('./toolbar.cjs');
const { createBrowserAccess } = require('./browser-access.cjs');
const { installContextPaste } = require('./context-paste.cjs');
const { createLanguage } = require('./language.cjs');
const { loadWindowState, trackWindowState } = require('./window-state.cjs');
const { createStartupWindow } = require('./startup-window.cjs');
const { createPreferences } = require('./preferences.cjs');
const { createUpdates, releasePage } = require('./updates.cjs');
const { createQuitGuard, createHiddenNotice } = require('./session-lifetime.cjs');

let maintenance;
try { maintenance = installerRequest(process.argv); } catch (error) {
  app.whenReady().then(() => { dialog.showErrorBox('StandTerm installer', error.message); app.exit(1); });
  return;
}
if (maintenance) {
  if (process.platform !== 'win32' || !app.isPackaged) { app.exit(1); return; }
  app.enableSandbox();
  app.setName('StandTerm Desktop Setup');
  const profile = path.join(app.getPath('appData'), 'StandTermDesktopEvaluation', 'maintenance');
  fs.mkdirSync(profile, { recursive: true });
  app.setPath('userData', profile);
  if (!app.requestSingleInstanceLock()) { app.exit(3); return; }
  app.whenReady().then(() => runInstaller(maintenance)).then(code => app.exit(code)).catch(() => app.exit(1));
  return;
}

// Installation events must never start Core or open the first-run wizard.
if (process.platform === 'win32' && app.isPackaged && isSquirrelEvent(process.argv)) {
  handleSquirrelEvent(app, shell, process.argv).then(() => app.quit()).catch(error => {
    dialog.showErrorBox('StandTerm shortcut setup failed', error.message);
    app.exit(1);
  });
  return;
}

let mode;
try { mode = desktopMode(process.argv); } catch (error) {
  app.whenReady().then(() => { dialog.showErrorBox('StandTerm Desktop', error.message); app.exit(1); });
  return;
}
app.setName('StandTerm Desktop');
if (process.platform === 'win32') {
  app.setAppUserModelId(`${APP_ID}.${mode}`);
  // Native occlusion can leave a restored Core view unable to receive input or capture.
  // Keep explicit focus, hide and minimize guards; reassess after Electron upgrades.
  const disabledFeatures = app.commandLine.getSwitchValue('disable-features');
  app.commandLine.appendSwitch('disable-features', [disabledFeatures, 'CalculateNativeWinOcclusion'].filter(Boolean).join(','));
}
app.enableSandbox();
const captureSmoke = process.argv.includes('--desktop-capture-smoke');
const smoke = process.argv.includes('--desktop-smoke') || captureSmoke;
// Denied camera/microphone probes must not enumerate the operator's real devices.
// This supplies synthetic devices, not permission grants or a fake chooser.
if (smoke) app.commandLine.appendSwitch('use-fake-device-for-media-stream');
// Tests must never focus an existing operator window through the instance lock.
if (smoke) app.setPath('userData', fs.mkdtempSync(path.join(os.tmpdir(), 'standterm-desktop-test-')));
else if (app.isPackaged) {
  const profile = path.join(app.getPath('appData'), 'StandTermDesktopEvaluation', mode);
  fs.mkdirSync(profile, { recursive: true });
  app.setPath('userData', profile);
}
const language = createLanguage(path.join(app.getPath('userData'), 'language.json'));
const { t } = language;
const preferences = createPreferences(path.join(app.getPath('userData'), 'desktop-settings.json'));
let child;
let desktopSession;
const expectedBackendExits = new WeakSet();
let win;
let windowState;
let startupWindow;
let tray;
let capture;
let captureTitle = '';
let pageTitle = 'StandTerm';
let closePending = false;
let quitting = false;
let stopped = false;
let exitCode = 0;
let booting = true;
let coreStore;
let coreManager;
let restartRequest;
let failurePending;
let confirmSessionQuit = async () => true;
let signaled = false;
const diagnostics = createDiagnostics(path.join(app.getPath('userData'), 'diagnostics'), {
  mode, version: app.getVersion(),
});

// Source runs have no packaged identity, so they compare only the Desktop version.
function installedRelease() {
  let core = null;
  try { core = JSON.parse(fs.readFileSync(path.join(__dirname, 'release-identity.json'), 'utf8')).coreVersion; } catch { /* Not packaged. */ }
  return { desktop: app.getVersion(), core };
}

function showWindow() {
  if (booting && startupWindow) { startupWindow.focus(); focusSetup(); return; }
  if (!win || win.isDestroyed()) { focusSetup(); return; }
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function closeStartupWindow() {
  startupWindow?.close();
  startupWindow = null;
}

function launchBackend(preparedCommand, port = 0) {
  diagnostics.write('backend_launch', { port });
  const root = smoke && process.env.STANDTERM_DESKTOP_TEST_ROOT
    ? path.resolve(process.env.STANDTERM_DESKTOP_TEST_ROOT) : path.resolve(__dirname, '..');
  const command = preparedCommand || backendCommand(root, process.platform, process.env);
  const backend = child = spawn(command.executable, [...command.args, '--port', String(port)], {
    cwd: command.cwd, windowsHide: true, shell: false,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  // Do not forward backend output: diagnostics and terminal metadata can be sensitive.
  child.stderr.resume();
  child.stdin.on('error', () => {});
  return new Promise((resolve, reject) => {
    let buffer = '';
    let received = false;
    let controlFailed = false;
    const timer = setTimeout(() => reject(new Error(
      'Backend startup timed out. Check the selected Python environment and backend availability.',
    )), 60000);
    function rejectControl(error) {
      controlFailed = true;
      clearTimeout(timer);
      const failure = controlResponseError(error.reason, error.field);
      diagnostics.write('backend_control_failed', { code: failure.code, reason: failure.reason,
        field: failure.field, bufferBytes: Buffer.byteLength(buffer),
        containsNul: buffer.includes('\0'), utf8Bom: buffer.startsWith('\uFEFF') });
      buffer = '';
      reject(failure);
    }
    child.once('error', error => {
      diagnostics.write('backend_spawn_failed', { code: error.code });
      clearTimeout(timer);
      reject(new Error('Cannot launch the backend. Prepare the platform venv described in desktop/README.md.'));
    });
    child.once('exit', code => {
      diagnostics.write('backend_exit', { exitCode: code, expected: expectedBackendExits.has(backend) || quitting });
      clearTimeout(timer);
      if (!received) reject(new Error('Backend exited before startup. Check its Python dependencies.'));
      else if (!booting && !quitting && !expectedBackendExits.has(backend)) {
        void handleCoreFailure(new Error('The owned Core backend stopped unexpectedly.'));
      }
    });
    child.stdout.on('data', chunk => {
      if (received || controlFailed) return;
      buffer += chunk.toString('utf8');
      if (Buffer.byteLength(buffer) > CONTROL_RESPONSE_LIMIT) {
        rejectControl(controlResponseError('too_large'));
        return;
      }
      const end = buffer.indexOf('\n');
      if (end < 0) return;
      clearTimeout(timer);
      try {
        const conflict = parsePortConflict(buffer.slice(0, end), port);
        if (conflict) { buffer = ''; reject(conflict); return; }
        const handoff = parseHandoff(buffer.slice(0, end));
        if (port && Number(new URL(handoff.origin).port) !== port) throw controlResponseError('unexpected_port', 'origin');
        received = true;
        buffer = '';
        diagnostics.write('backend_ready', { port: Number(new URL(handoff.origin).port) });
        resolve(handoff);
      } catch (error) {
        rejectControl(error);
      }
    });
  });
}

function requestBackendStatus(handoff) {
  return new Promise((resolve, reject) => {
    const req = http.get(`${handoff.origin}/launcher/status`, {
      headers: { 'X-StandTerm-Launcher-Token': handoff.launcher_token },
      timeout: 3000,
    }, res => {
      let body = '';
      res.on('data', chunk => {
        body += chunk;
        if (body.length > 8192) req.destroy(new Error('Invalid backend status.'));
      });
      res.on('end', () => {
        try {
          const data = JSON.parse(body);
          if (res.statusCode !== 200 || data.status !== 'ok'
              || data.instance_id !== handoff.instance_id) throw new Error();
          resolve(data);
        } catch { reject(new Error('The HTTP backend does not match the launched instance.')); }
      });
    });
    req.on('timeout', () => req.destroy(Object.assign(new Error('Backend connection timed out.'), { code: 'ETIMEDOUT' })));
    req.on('error', error => reject(Object.assign(
      new Error('Cannot reach the owned backend over loopback.'), { code: error.code },
    )));
  });
}

async function verifyBackend(handoff) {
  // Windows may establish WSL localhost forwarding after Python starts listening.
  const deadline = Date.now() + 15000;
  const started = Date.now();
  let attempt = 0;
  while (true) {
    try {
      attempt++;
      await requestBackendStatus(handoff);
      diagnostics.write('backend_verified', { port: Number(new URL(handoff.origin).port), attempt, elapsedMs: Date.now() - started });
      return;
    } catch (error) {
      diagnostics.write('backend_verify_retry', { port: Number(new URL(handoff.origin).port), code: error.code, attempt, elapsedMs: Date.now() - started });
      if (!['ECONNREFUSED', 'ECONNRESET', 'ETIMEDOUT'].includes(error.code)
          || Date.now() >= deadline || child.exitCode !== null) throw error;
      await new Promise(resolve => setTimeout(resolve, 250));
    }
  }
}

function createTray() {
  // A small code-native terminal glyph, also usable before production artwork exists.
  const size = 32;
  const pixels = Buffer.alloc(size * size * 4);
  for (let y = 0; y < size; y++) for (let x = 0; x < size; x++) {
    const glyph = (x >= 7 && x <= 14 && Math.abs(y - 15) === x - 7)
      || (y >= 22 && y <= 24 && x >= 18 && x <= 25);
    const index = (y * size + x) * 4;
    pixels[index] = glyph ? 255 : 35;
    pixels[index + 1] = glyph ? 255 : 35;
    pixels[index + 2] = glyph ? 255 : 35;
    pixels[index + 3] = 255;
  }
  const icon = nativeImage.createFromBitmap(pixels, { width: size, height: size });
  tray = new Tray(icon);
  tray.setToolTip('StandTerm Desktop');
  updateTrayMenu();
  tray.on('click', showWindow);
  return icon;
}

function updateTrayMenu() {
  tray?.setContextMenu(Menu.buildFromTemplate([
    { label: t('desktop.menu.open'), click: showWindow },
    { type: 'separator' },
    { label: t('desktop.menu.quit'), click: () => app.quit() },
  ]));
}

async function start() {
  startupWindow = createStartupWindow(MODES[mode], language);
  await startupWindow.ready;
  if (quitting) return;
  diagnostics.write('setup_start');
  if (app.isPackaged && !smoke) {
    coreStore = await installedStore(app.getPath('userData'), process.resourcesPath, app.getVersion());
    coreManager = coreController({ store: coreStore, prepareBundled: () => preparePackagedBackend(mode, { language }),
      manage: action => manageCore(mode, action, { language }), dialog, t,
      openLogs: () => shell.openPath(path.dirname(diagnostics.file)),
      restart: action => { restartRequest = { action }; app.quit(); },
    });
  }
  const prepared = coreManager ? await coreManager.prepare() : null;
  diagnostics.write('setup_ready');
  const settingsPath = path.join(app.getPath('userData'), `port-${mode}.json`);
  const testPort = smoke ? process.env.STANDTERM_DESKTOP_TEST_PORT : undefined;
  let testPortChanges = 0;
  if (testPort !== undefined) {
    const port = Number(testPort);
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('Invalid smoke port.');
    fs.writeFileSync(settingsPath, JSON.stringify({ version: 1, port }), { flag: 'wx' });
  }
  const handoff = await startWithPort({
    settingsPath, t,
    launch: port => launchBackend(prepared, port), verify: verifyBackend, stop: stopBackend,
    checkHost: process.platform === 'win32' && mode === 'wsl' ? async (port, options) => {
      try { await checkHostPort(port, options); }
      catch (error) { diagnostics.write('host_port_rejected', { port, code: error.code }); throw error; }
    } : undefined,
    confirm: async (port, candidate, reason) => {
      diagnostics.write('port_change', { port, candidate });
      if (smoke) { testPortChanges++; console.log(`Port smoke: approved replacement ${port} -> ${candidate} (${reason || 'backend_address_in_use'}).`); return 'remember'; }
      const message = reason === 'host_permission_denied' ? 'desktop.port.confirm_permission'
        : reason === 'host_address_in_use' ? 'desktop.port.confirm_host_in_use' : 'desktop.port.confirm_in_use';
      const answer = await dialog.showMessageBox({ type: 'question', title: MODES[mode],
        message: t(message, { port, candidate }), detail: t('desktop.port.change_detail'),
        buttons: [t('desktop.common.cancel'), t('desktop.port.use_once'), t('desktop.port.use_and_remember')],
        defaultId: 0, cancelId: 0, noLink: true });
      return ['cancel', 'once', 'remember'][answer.response];
    },
    notify: message => smoke ? console.warn(message) : dialog.showMessageBox({ type: 'warning', title: MODES[mode], message }),
  });
  if (smoke) {
    const saved = JSON.parse(fs.readFileSync(settingsPath, 'utf8'));
    if (saved.port !== Number(new URL(handoff.origin).port)
        || (testPort !== undefined && (testPortChanges !== 1 || saved.port === Number(testPort)))) {
      throw new Error('Port smoke did not verify and remember the approved replacement.');
    }
  }
  const browserOptions = browserSessionOptions(mode, smoke);
  desktopSession = session.fromPartition(browserOptions.partition, browserOptions.options);
  await desktopSession.setProxy({ mode: 'direct' });
  desktopSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  desktopSession.setPermissionCheckHandler(() => false);
  desktopSession.setDevicePermissionHandler(() => false);
  desktopSession.webRequest.onBeforeRequest((details, callback) => {
    callback({ cancel: !allowedRequest(details.url, handoff.origin) });
  });
  await resetBrowserAuthentication(desktopSession);
  await desktopSession.cookies.set({
    url: handoff.origin, name: handoff.cookie_name, value: handoff.session_token,
    httpOnly: true, sameSite: 'strict', path: '/',
  });
  handoff.session_token = '';
  // Retain launcher authority only in the main process for explicit native
  // Browser Access actions; it is never passed to either renderer or persisted.
  const launcherToken = handoff.launcher_token;
  handoff.launcher_token = '';
  confirmSessionQuit = createQuitGuard({
    status: () => requestBackendStatus({ origin: handoff.origin, instance_id: handoff.instance_id, launcher_token: launcherToken }),
    confirm: async count => {
      if (!win || win.isDestroyed()) return true;
      showWindow();
      const answer = await dialog.showMessageBox(win, { type: 'warning', title: t('desktop.menu.quit'),
        message: t('desktop.quit.confirm_message'), detail: t('desktop.quit.confirm_detail', { count }),
        buttons: [t('desktop.common.cancel'), t('desktop.menu.quit')], defaultId: 0, cancelId: 0, noLink: true });
      return answer.response === 1;
    },
  });
  let icon;
  if (!smoke) {
    try { icon = createTray(); } catch { tray = null; }
  }
  const windowStatePath = path.join(app.getPath('userData'), `window-${mode}.json`);
  const savedWindow = loadWindowState(windowStatePath, screen);
  win = new BrowserWindow({
    title: MODES[mode], ...savedWindow.options, show: false, icon,
    webPreferences: {
      partition: 'standterm-desktop-toolbar', preload: path.join(__dirname, 'toolbar-preload.cjs'),
      // The trusted status strip must keep timers/notices current when unfocused.
      // Capture focus/visibility guards and Core's own preferences stay unchanged.
      backgroundThrottling: false,
      nodeIntegration: false, contextIsolation: true,
      sandbox: true, webSecurity: true, webviewTag: false,
      allowRunningInsecureContent: false, devTools: true,
    },
  });
  windowState = trackWindowState(win, windowStatePath, savedWindow,
    () => diagnostics.write('window_state_save_failed'));
  const coreView = new WebContentsView({ webPreferences: {
    session: desktopSession, nodeIntegration: false, contextIsolation: true,
    sandbox: true, webSecurity: true, webviewTag: false, allowRunningInsecureContent: false, devTools: true,
  } });
  const contents = coreView.webContents;
  const commands = createUiCommands(win, contents, handoff.origin, t, locale => {
    const result = language.sync(locale);
    if (result.persisted === false) diagnostics.write('language_cache_failed');
    if (!result.changed) return;
    rebuildMenu();
    updateTrayMenu();
    toolbar.send({ locale: language.locale });
  });
  let toolbar;
  const updateTitle = () => {
    if (!win.isDestroyed()) win.setTitle(`${captureTitle ? `[${captureTitle}] ` : ''}${MODES[mode]} - ${pageTitle}`);
  };
  capture = new DesktopCapture(win, {
    contents, t,
    onDiagnostic: state => diagnostics.write('capture_failed', state),
    onChange: (value, state) => { captureTitle = value; updateTitle(); toolbar?.send(state); },
    notify: async (message, error) => toolbar?.notify(message, error),
    ...(smoke ? { notify: async (message, error) => {
      if (error) console.error(message);
    } } : {}),
  });
  toolbar = installToolbar(win, coreView, capture, commands, language.locale);
  installContextPaste(win, contents, handoff.origin, toolbar.notify, t);
  const browserAccess = createBrowserAccess({ origin: handoff.origin, session: desktopSession, launcherToken,
    t,
    available: () => !win.isDestroyed() && !contents.isDestroyed() && allowedNavigation(contents.getURL(), handoff.origin),
    confirm: async () => {
      const result = await dialog.showMessageBox(win, { type: 'warning', title: t('desktop.browser_access.confirm_title'),
        message: t('desktop.browser_access.confirm_message'), detail: t('desktop.browser_access.confirm_detail'),
        buttons: [t('desktop.common.cancel'), t('desktop.browser_access.continue')], defaultId: 0, cancelId: 0, noLink: true });
      return result.response === 1;
    },
    copy: value => clipboard.writeText(value), open: value => shell.openExternal(value), notify: toolbar.notify,
    developer: () => preferences.get('developerItems'),
  });
  win.once('closed', browserAccess.dispose);
  contents.on('page-title-updated', (event, title) => {
    event.preventDefault();
    pageTitle = title;
    updateTitle();
  });
  const connectionInfo = agentConnectionInfo({ origin: handoff.origin, instanceId: handoff.instance_id, mode });
  const coreVersion = () => handoff.core_version || t('desktop.about.unknown_version');
  const coreBuild = () => prepared?.source === 'git' ? prepared.coreSource
    : handoff.core_bundle_id || t('desktop.about.unmanaged_source');
  const pythonVersion = () => handoff.python_version || t('desktop.about.unknown_version');
  const buildLabel = () => t(prepared?.source === 'git' ? 'desktop.about.git_revision' : 'desktop.about.bundle_sha256');
  const aboutDetails = () => t('desktop.about.details', { core_version: coreVersion(), build_label: buildLabel(),
    core_build: coreBuild(), backend: MODES[mode], python_version: pythonVersion(),
    electron_version: process.versions.electron, chromium_version: process.versions.chrome,
    node_version: process.versions.node, platform: process.platform, arch: process.arch });
  const showAbout = async () => {
    const answer = await dialog.showMessageBox(win, { type: 'info', title: t('desktop.menu.about'),
      message: t('desktop.about.desktop_version', { version: app.getVersion() }),
      detail: preferences.get('developerItems') ? aboutDetails() : t('desktop.about.summary', { core_version: coreVersion(), backend: MODES[mode] }),
      buttons: [t('desktop.common.ok'), t('desktop.about.copy_details')], defaultId: 0, cancelId: 0, noLink: true });
    if (answer.response === 1) {
      clipboard.writeText(`${t('desktop.about.desktop_version', { version: app.getVersion() })}\n${aboutDetails()}`);
      await toolbar.notify(t('desktop.about.details_copied'));
    }
  };
  const webBrowser = createWebBrowser({ owner: win, origin: handoff.origin, t,
    openExternal: url => shell.openExternal(url), copyText: text => clipboard.writeText(text),
    showItem: file => shell.showItemInFolder(file) });
  const updateSession = session.fromPartition('standterm-updates', { cache: false });
  updateSession.setUserAgent('StandTerm-Desktop');
  const updates = createUpdates({ current: installedRelease(), platform: process.platform, arch: process.arch,
    fetch: (url, options) => updateSession.fetch(url, options), preferences,
    onAvailable: (release, isNew) => {
      showUpdateState();
      if (isNew) void toolbar.notifyWhenFocused(t('desktop.update.notice', { version: release.desktop }),
        () => openReleasePage(release), t('desktop.update.view'));
    },
    onError: () => diagnostics.write('update_check_failed'),
  });
  const openReleasePage = async release => {
    try { await shell.openExternal(releasePage(release)); } catch { await toolbar.notify(t('desktop.external_browser.failed'), true); }
  };
  const showUpdateState = () => { rebuildMenu(); toolbar.send({ updateAvailable: !!updates.available }); };
  const checkForUpdates = async () => {
    const title = t('desktop.update.title');
    let release;
    try {
      await toolbar.notify(t('desktop.update.checking'));
      release = await updates.check();
    } catch {
      diagnostics.write('update_check_failed');
      if (!win.isDestroyed()) await dialog.showMessageBox(win, { type: 'warning', title, message: t('desktop.update.failed'),
        detail: t('desktop.update.failed_detail'), buttons: [t('desktop.common.ok')], noLink: true });
      return;
    }
    if (win.isDestroyed()) return;
    showUpdateState();
    if (!release) {
      await dialog.showMessageBox(win, { type: 'info', title, message: t('desktop.update.current'),
        detail: t('desktop.about.desktop_version', { version: app.getVersion() }), buttons: [t('desktop.common.ok')], noLink: true });
      return;
    }
    const answer = await dialog.showMessageBox(win, { type: 'info', title,
      message: t('desktop.update.available', { version: release.desktop }),
      detail: t('desktop.update.available_detail', { current: app.getVersion() }),
      buttons: [t('desktop.common.cancel'), t('desktop.update.open_page')], defaultId: 1, cancelId: 0, noLink: true });
    if (answer.response === 1) await openReleasePage(release);
  };
  win.once('closed', () => updates.stop());
  const openStatus = createStatusWindow(win, () => ({ rows: [
    [t('desktop.diagnostics.desktop_version'), app.getVersion()], [t('desktop.diagnostics.backend_mode'), MODES[mode]],
    [t('desktop.diagnostics.core_version'), coreVersion()], [buildLabel(), coreBuild()], [t('desktop.diagnostics.python_version'), pythonVersion()],
    [t('desktop.diagnostics.backend_url'), handoff.origin], [t('desktop.diagnostics.instance_id'), handoff.instance_id],
    [t('desktop.diagnostics.platform'), `${process.platform} / ${process.arch}`],
    [t('desktop.diagnostics.engines'), `${process.versions.electron} / ${process.versions.chrome} / ${process.versions.node}`],
    [t('desktop.diagnostics.backend_process'), t(child && child.exitCode === null && child.signalCode === null ? 'desktop.diagnostics.running' : 'desktop.diagnostics.stopped')],
    [t('desktop.diagnostics.renderer_process'), t(contents.isCrashed() ? 'desktop.diagnostics.crashed' : 'desktop.diagnostics.running')],
    [t('desktop.diagnostics.browser_storage'), t(smoke ? 'desktop.diagnostics.storage_temporary' : 'desktop.diagnostics.storage_persistent')],
    [t('desktop.diagnostics.profile_directory'), app.getPath('userData')], [t('desktop.diagnostics.port_settings'), settingsPath],
    [t('desktop.diagnostics.log_file'), diagnostics.file], [t('desktop.diagnostics.log_writable'), t(diagnostics.available ? 'desktop.diagnostics.log_write_ok' : 'desktop.diagnostics.log_write_failed')],
    [t('desktop.diagnostics.security'), t('desktop.diagnostics.security_detail')],
  ], events: diagnostics.snapshot() }), {
    copyUrl: () => clipboard.writeText(connectionInfo.base_url), i18n: language,
  });
  // Electron names role items in English only.
  const roleItem = role => ({ role, label: t(`desktop.menu.role_${role.toLowerCase()}`) });
  const openLogs = async () => {
    const error = await shell.openPath(diagnostics.directory);
    if (error) await dialog.showMessageBox(win, { type: 'warning', message: t('desktop.diagnostics.folder_failed'), detail: diagnostics.directory });
  };
  function rebuildMenu() {
    const developer = preferences.get('developerItems');
    Menu.setApplicationMenu(Menu.buildFromTemplate([
      { id: 'standterm', label: 'StandTerm', submenu: [
        commands.item('settings'),
        { label: t('desktop.menu.capture_settings'), click: () => capture.configure() },
        browserAccess.menu,
        { type: 'separator' },
        commands.item('newTab'), commands.item('closeTab'), commands.item('closeAll'),
        commands.item('files'), commands.item('pip'),
        { type: 'separator' },
        ...(process.platform === 'darwin' ? [{ label: t('desktop.menu.show'), click: showWindow }, { role: 'services' }, { type: 'separator' }, { role: 'hide' }, { role: 'hideOthers' }, { role: 'unhide' }, { type: 'separator' }] : []),
        // Ctrl+Q is terminal input on Windows and Linux.
        { label: t('desktop.menu.quit'), accelerator: process.platform === 'darwin' ? 'Command+Q' : undefined, click: () => app.quit() },
      ] },
      { id: 'edit', label: t('desktop.toolbar.menu_edit'), submenu: [
        roleItem('undo'), roleItem('redo'), { type: 'separator' },
        roleItem('cut'), roleItem('copy'), roleItem('paste'), roleItem('delete'), { type: 'separator' }, roleItem('selectAll'),
      ] },
      agentMenu({
        t,
        uiItems: [commands.item('agentPanel'), commands.item('pauseAgent'), { type: 'separator' }],
        showHelp: () => dialog.showMessageBox(win, {
          type: 'info', title: 'StandTerm Agent', message: t('desktop.agent.help_title'),
          detail: ['desktop.agent.help_permissions', 'desktop.agent.help_environment',
            'desktop.agent.help_connection', 'desktop.agent.help_skills'].map(key => t(key)).join('\n\n'),
          buttons: [t('desktop.common.ok')], noLink: true,
        }),
      }),
      { id: 'view', label: t('desktop.toolbar.menu_view'), submenu: [
        roleItem('resetZoom'), roleItem('zoomIn'), roleItem('zoomOut'), roleItem('togglefullscreen'),
        { type: 'separator' },
        ...capture.menu().submenu,
      ] },
      helpMenu({ t, developer, logWritable: diagnostics.available, update: updates.available, automatic: preferences.get('checkUpdates'),
        checkForUpdates,
        openRelease: () => openReleasePage(updates.available),
        setAutomatic: checkUpdates => { preferences.set({ checkUpdates }); rebuildMenu(); void updates.checkWhenDue(); },
        setDeveloper: developerItems => { preferences.set({ developerItems }); if (!developerItems) webBrowser.close(); rebuildMenu(); },
        openLogs, showAbout,
        // Git mode is already an advanced setup, so its manager stays reachable.
        coreSource: coreManager && (developer || prepared?.source === 'git') ? () => {
          void coreManager.showManager().catch(error => dialog.showErrorBox(t('desktop.startup.management_unavailable'), error.message));
        } : null,
        developerItems: developer ? [{ id: 'web-browser', label: t('desktop.menu.web_browser'), type: 'checkbox',
          checked: preferences.get('webBrowser'), click: item => {
            preferences.set({ webBrowser: item.checked });
            if (!item.checked) webBrowser.close();
          } }, ...diagnosticsItems({ origin: handoff.origin, mode, instanceId: handoff.instance_id,
        t,
        version: app.getVersion(), coreVersion: handoff.core_version, logger: diagnostics, persistent: !smoke,
        copyText: text => clipboard.writeText(text),
        openStatus: () => openStatus().catch(() => {
          if (!win.isDestroyed()) dialog.showMessageBox(win, { type: 'warning', message: t('desktop.diagnostics.open_failed') });
        }),
        openTools: async () => {
          const opened = await openDeveloperTools(contents, async () => {
            const answer = await dialog.showMessageBox(win, { type: 'warning', title: t('desktop.diagnostics.devtools_title'),
              message: t('desktop.diagnostics.devtools_message'), detail: t('desktop.diagnostics.devtools_detail'),
              buttons: [t('desktop.common.cancel'), t('desktop.diagnostics.devtools_open')], defaultId: 0, cancelId: 0, noLink: true });
            return answer.response === 1;
          });
          if (opened) diagnostics.write('devtools_opened');
        },
        })] : [] }),
    ]));
    capture.update();
  }
  showUpdateState();
  const webBrowserEnabled = () => preferences.get('developerItems') && preferences.get('webBrowser');
  const openExternal = createExternalOpener({ origin: handoff.origin, owner: contents,
    confirm: async url => {
      const { host } = new URL(url);
      if (webBrowserEnabled()) {
        const answer = await dialog.showMessageBox(win, { type: 'question', title: t('desktop.external_browser.choose_title'),
          message: t('desktop.external_browser.choose_message', { host }),
          detail: t('desktop.external_browser.choose_detail', { url }),
          buttons: [t('desktop.common.cancel'), t('desktop.external_browser.open'), t('desktop.external_browser.open_internal')],
          defaultId: 0, cancelId: 0, noLink: true });
        return [false, true, 'internal'][answer.response];
      }
      const answer = await dialog.showMessageBox(win, { type: 'question', title: t('desktop.external_browser.title'),
        message: t('desktop.external_browser.message', { host }),
        detail: t('desktop.external_browser.detail', { url }),
        buttons: [t('desktop.common.cancel'), t('desktop.external_browser.open')], defaultId: 0, cancelId: 0, noLink: true });
      return answer.response === 1;
    },
    open: (url, choice) => choice === 'internal' ? webBrowser.open(url) : shell.openExternal(url),
    reject: () => { void toolbar.notify(t('desktop.external_browser.blocked'), true); },
    notify: () => dialog.showMessageBox(win, { type: 'warning', message: t('desktop.external_browser.failed'),
      detail: t('desktop.external_browser.failure_hint') }),
  });
  installFloatingWindows(win, handoff.origin, openExternal, contents, (result, owner) => {
    if (result.state === 'completed' && result.path) {
      void toolbar.notifyWhenFocused(t('desktop.download.complete', { name: path.basename(result.path) }),
        () => shell.showItemInFolder(result.path));
      return;
    }
    // An unconfirmed download needs attention, so it stays a dialog.
    void dialog.showMessageBox(owner, {
      type: 'warning', title: t('desktop.download.title'), message: t('desktop.download.incomplete'),
      detail: t('desktop.download.retry'), buttons: [t('desktop.download.close')],
      defaultId: 0, cancelId: 0, noLink: true,
    }).catch(() => diagnostics.write('download_notice_failed'));
  });
  contents.on('will-navigate', (event, url) => {
    if (!allowedNavigation(url, handoff.origin)) event.preventDefault();
  });
  contents.on('will-redirect', (event, url) => {
    if (!allowedNavigation(url, handoff.origin)) event.preventDefault();
  });
  contents.on('will-attach-webview', event => event.preventDefault());
  const notifyHidden = createHiddenNotice({ tray, platform: process.platform, t });
  win.on('close', event => {
    if (capture.active || capture.confirming || closePending) {
      event.preventDefault();
      if (!quitting && !closePending) {
        closePending = true;
        capture.confirmStop('close').then(allowed => {
          closePending = false;
          if (allowed) win.close();
        }).catch(() => { closePending = false; });
      }
      return;
    }
    if (!quitting && !smoke) {
      event.preventDefault();
      // Without a tray, quit while the window still exists so the operator can cancel.
      if (!tray) { app.quit(); return; }
      win.hide();
      notifyHidden();
    }
  });
  // A hidden/minimized page may stop producing frames. Finalize rather than
  // presenting a frozen recording as ongoing capture.
  win.on('minimize', () => { if (capture.active) void capture.stop(); });
  win.on('hide', () => { if (capture.active) void capture.stop(); });
  win.on('enter-full-screen', () => { if (capture.active) void capture.stop(); });
  contents.on('did-start-navigation', (_event, _url, _inPlace, isMainFrame) => {
    if (isMainFrame && capture.active) void capture.stop();
  });
  contents.on('render-process-gone', () => {
    void handleCoreFailure(new Error('The Core renderer stopped unexpectedly.'));
  });
  await win.loadURL(toolbar.url);
  if (process.platform !== 'darwin') win.setMenuBarVisibility(false);
  toolbar.layout();
  await contents.loadURL(`${handoff.origin}/${smoke ? '?debug=1' : ''}`);
  if (child.exitCode !== null || child.signalCode !== null) throw new Error('The owned Core exited during startup.');
  child.stdin.write(JSON.stringify({ type: 'standterm_desktop_window_ready', version: 1 }) + '\n');
  diagnostics.write('window_ready', { port: Number(new URL(handoff.origin).port) });
  // Apply outer bounds after native frame/menu initialization, before maximizing.
  const { x, y, width, height } = savedWindow.options;
  win.setBounds({ x, y, width, height });
  if (savedWindow.maximized) win.maximize();
  booting = false;
  showWindow();
  closeStartupWindow();
  if (!smoke) updates.start();
  if (smoke) {
    // WebContentsView visibility follows its owner; exercise a real visible UI.
    contents.focus();
    await require('./smoke.cjs').run(win, handoff.origin, contents, browserAccess);
    if (captureSmoke) {
      showWindow();
      await require('./test/capture-smoke.cjs').run(win, capture, contents);
    }
    console.log('Desktop smoke: authenticated terminal, sandbox and navigation checks passed.');
    app.quit();
  }
}

async function stopBackend() {
  if (child) expectedBackendExits.add(child);
  await stopOwnedBackend(child);
}

async function handleCoreFailure(error) {
  if (failurePending || quitting) return;
  closeStartupWindow();
  failurePending = true;
  booting = true;
  diagnostics.write('core_failed', { code: error.code });
  try {
    await stopBackend();
    if (coreManager) {
      if (await coreManager.failure(error) === 'quit') app.quit();
    } else {
      exitCode = 1;
      if (smoke) console.error(error.stack || error.message);
      else dialog.showErrorBox(t('desktop.startup.start_failed'), t('desktop.startup.diagnostics_detail', { error: error.message, path: diagnostics.file }));
      app.quit();
    }
  } catch (failure) {
    restartRequest = null;
    dialog.showErrorBox(t('desktop.startup.recovery_failed'), failure.message);
    app.quit();
  } finally { failurePending = false; }
}

async function finishBackendAndBrowser() {
  try { await stopBackend(); }
  finally {
    if (desktopSession) {
      try { await resetBrowserAuthentication(desktopSession); }
      finally { desktopSession.flushStorageData(); }
    }
  }
}

app.on('before-quit', event => {
  if (stopped) return;
  event.preventDefault();
  if (quitting) return;
  quitting = true;
  diagnostics.write('shutdown');
  (async () => {
    if (!await confirmSetupQuit()) { restartRequest = null; quitting = false; return; }
    // Restarts already warned about sessions; signals and automation cannot answer a prompt.
    if (!restartRequest && !signaled && !smoke && !await confirmSessionQuit()) { quitting = false; return; }
    if (capture?.active || capture?.confirming) {
      const allowed = smoke ? (await capture.stop(), true) : await capture.confirmStop('quit').catch(() => false);
      if (!allowed) { restartRequest = null; quitting = false; return; }
    }
    cancelSetup();
    windowState?.save();
    closeStartupWindow();
    await finishBackendAndBrowser();
    if (restartRequest) {
      if (restartRequest.action) await coreStore.queue(restartRequest.action);
      app.relaunch();
    }
    stopped = true;
    if (tray) tray.destroy();
    app.exit(exitCode);
  })().catch(error => {
    restartRequest = null;
    if (!smoke) dialog.showErrorBox(t('desktop.startup.shutdown_failed'), error.message);
    stopped = true;
    app.exit(1);
  });
});
app.on('window-all-closed', () => { if (!tray && !booting) app.quit(); });
app.on('activate', showWindow);
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  diagnostics.write('startup');
  app.on('second-instance', showWindow);
  app.whenReady().then(start).catch(error => {
    closeStartupWindow();
    diagnostics.write('startup_failed', { code: error.code });
    if (error.code === 'SETUP_CANCELED') { app.quit(); return; }
    void handleCoreFailure(error);
  });
}
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => { signaled = true; app.quit(); });
