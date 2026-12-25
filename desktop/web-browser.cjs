'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { randomUUID } = require('node:crypto');
const { create } = require('./i18n.js');
const { externalUrl, loopbackHost } = require('./external-links.cjs');
const { returnFocus } = require('./floating-windows.cjs');

const ABORTED = -3; // net::ERR_ABORTED, also reported when another navigation replaces this one.

// Pages may load ordinary web content, but never Core or another service on this computer.
function allowedWebRequest(raw) {
  try {
    const url = new URL(raw);
    if (['data:', 'blob:'].includes(url.protocol)) return true;
    return ['http:', 'https:', 'ws:', 'wss:'].includes(url.protocol) && !loopbackHost(url.hostname);
  } catch { return false; }
}

// A public name can point at this computer. Electron turns off Chromium's own check for that.
async function pointsToThisComputer(raw, resolveHost) {
  try {
    const { hostname, protocol } = new URL(raw);
    if (['data:', 'blob:'].includes(protocol)) return false;
    const { endpoints } = await resolveHost(hostname.replace(/^\[|\]$/g, ''));
    return endpoints.some(({ address }) => loopbackHost(address.includes(':') ? `[${address}]` : address));
  } catch { return false; /* The request reports its own error, or a proxy resolves the name. */ }
}

// Sites need an ordinary Chromium identity, not the application name and version.
function browserUserAgent(value) {
  return [/^Mozilla\/\S+ \([^)]*\)/, /AppleWebKit\/\S+ \([^)]*\)/, /Chrome\/\S+/, /Safari\/\S+/]
    .map(part => value.match(part)?.[0]).filter(Boolean).join(' ');
}

// Windows warns before opening a program from the internet only when the file carries this mark.
async function markFromInternet(file, platform = process.platform) {
  if (platform !== 'win32') return;
  try { await fs.promises.writeFile(`${file}:Zone.Identifier`, '[ZoneTransfer]\r\nZoneId=3\r\n', { flag: 'wx' }); }
  catch { /* Already marked, or the file system has no alternate streams. */ }
}

function windowTitle(raw, title) {
  let origin = '';
  try { origin = new URL(raw).origin; } catch { /* Nothing has loaded yet. */ }
  // The address comes first so a page cannot present another one as its own.
  return [origin, String(title || '').replace(/\s+/g, ' ').slice(0, 120)].filter(Boolean).join(' - ');
}

function createWebBrowser({ owner, origin, openExternal, copyText, showItem, t = create('en').t, prepareSession = () => {} }) {
  const { app, BrowserWindow, Menu, dialog, session } = require('electron');
  let current = null;
  let asking = false;

  const allowed = raw => externalUrl(raw, origin);

  async function offerSystemBrowser(target, message, raw) {
    if (asking || target.isDestroyed()) return;
    asking = true;
    try {
      const url = allowed(raw);
      const answer = await dialog.showMessageBox(target, { type: 'info', title: t('desktop.web.title'), message,
        detail: url || '', buttons: [t('desktop.common.ok'), ...(url ? [t('desktop.external_browser.open')] : [])],
        defaultId: 0, cancelId: 0, noLink: true });
      if (url && answer.response === 1) await openExternal(url);
    } finally { asking = false; }
  }

  function openWindow() {
    const id = `standterm-web-${randomUUID()}`;
    // A partition without the persist: prefix stays in memory and shares nothing with Core.
    const isolated = session.fromPartition(id);
    isolated.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    isolated.setPermissionCheckHandler(() => false);
    isolated.setDevicePermissionHandler(() => false);
    isolated.setUserAgent(browserUserAgent(app.userAgentFallback));
    isolated.webRequest.onBeforeRequest((details, callback) => {
      if (!allowedWebRequest(details.url)) { callback({ cancel: true }); return; }
      void pointsToThisComputer(details.url, host => isolated.resolveHost(host)).then(cancel => callback({ cancel }));
    });
    prepareSession(isolated);
    const target = new BrowserWindow({ title: t('desktop.web.title'), width: 1100, height: 800, show: false,
      webPreferences: { session: isolated, sandbox: true, contextIsolation: true, nodeIntegration: false,
        webviewTag: false, devTools: false, spellcheck: false, safeDialogs: true } });
    returnFocus(target, owner);
    const contents = target.webContents;
    const report = (message, url) => { offerSystemBrowser(target, message, url).catch(() => {}); };
    const go = raw => {
      const url = allowed(raw);
      if (url) contents.loadURL(url).catch(() => { /* did-fail-load reports it. */ });
      else report(t('desktop.external_browser.blocked'), '');
    };

    const items = () => {
      const history = contents.navigationHistory;
      const url = allowed(contents.getURL());
      return {
        back: { label: t('desktop.web.back'), accelerator: 'Alt+Left', enabled: history.canGoBack(), click: () => history.goBack() },
        forward: { label: t('desktop.web.forward'), accelerator: 'Alt+Right', enabled: history.canGoForward(), click: () => history.goForward() },
        reload: { label: t('desktop.web.reload'), accelerator: 'CommandOrControl+R', click: () => contents.reload() },
        copy: { label: t('desktop.web.copy_address'), enabled: !!url, click: () => copyText(url) },
        external: { label: t('desktop.external_browser.open'), enabled: !!url,
          click: () => { Promise.resolve(openExternal(url)).catch(() => report(t('desktop.external_browser.failed'), '')); } },
        close: { label: t('desktop.web.close'), accelerator: 'CommandOrControl+W', click: () => target.close() },
      };
    };
    const role = name => ({ role: name, label: t(`desktop.menu.role_${name.toLowerCase()}`) });
    const update = () => {
      if (target.isDestroyed()) return;
      target.setTitle(windowTitle(contents.getURL(), contents.getTitle()) || t('desktop.web.title'));
      // macOS has one application menu; the context menu carries the same actions there.
      if (process.platform === 'darwin') return;
      const { back, forward, reload, copy, external, close } = items();
      target.setMenu(Menu.buildFromTemplate([
        { label: t('desktop.web.page'), submenu: [back, forward, reload, { type: 'separator' }, copy, external,
          { type: 'separator' }, close] },
        { label: t('desktop.toolbar.menu_edit'), submenu: ['cut', 'copy', 'paste', 'selectAll'].map(role) },
        { label: t('desktop.toolbar.menu_view'), submenu: ['resetZoom', 'zoomIn', 'zoomOut'].map(role) },
      ]));
    };

    const guard = (event, raw) => {
      if (allowed(raw)) return;
      event.preventDefault();
      if (event.isMainFrame !== false) report(t('desktop.external_browser.blocked'), '');
    };
    contents.on('will-navigate', event => guard(event, event.url));
    contents.on('will-redirect', event => { if (event.isMainFrame) guard(event, event.url); });
    contents.on('will-attach-webview', event => event.preventDefault());
    contents.on('will-prevent-unload', event => event.preventDefault());
    // Bluetooth otherwise selects the first device it finds.
    contents.on('select-bluetooth-device', (event, _devices, callback) => { event.preventDefault(); callback(''); });
    // One window only: links that ask for another one replace this page.
    contents.setWindowOpenHandler(({ url }) => {
      if (url && url !== 'about:blank') setImmediate(() => { if (!target.isDestroyed()) go(url); });
      return { action: 'deny' };
    });
    contents.on('page-title-updated', event => { event.preventDefault(); update(); });
    for (const event of ['did-navigate', 'did-navigate-in-page', 'did-finish-load']) contents.on(event, update);
    contents.on('did-fail-load', (_event, code, _description, url, isMainFrame) => {
      if (isMainFrame && code !== ABORTED) report(t('desktop.web.failed'), url);
    });
    contents.on('context-menu', (_event, params) => {
      const link = allowed(params.linkURL);
      const { back, forward, reload, copy, external, close } = items();
      Menu.buildFromTemplate([
        ...(params.isEditable ? [role('cut'), role('copy'), role('paste')] : params.selectionText ? [role('copy')] : []),
        ...(link ? [{ label: t('desktop.web.copy_link'), click: () => copyText(link) }] : []),
        { type: 'separator' }, back, forward, reload, { type: 'separator' }, copy, external, { type: 'separator' }, close,
      ]).popup({ window: target });
    });
    const downloads = new Set();
    let choosing = null;
    const clear = () => { isolated.clearStorageData().catch(() => { /* The in-memory partition ends with the process. */ }); };
    const downloadDone = async (state, file) => {
      if (state === 'completed') await markFromInternet(file);
      const parent = target.isDestroyed() ? owner : target;
      if (state === 'cancelled' || parent.isDestroyed()) return;
      if (state !== 'completed') {
        await dialog.showMessageBox(parent, { type: 'warning', title: t('desktop.download.title'), message: t('desktop.download.incomplete'),
          detail: t('desktop.download.retry'), buttons: [t('desktop.download.close')], defaultId: 0, cancelId: 0, noLink: true });
        return;
      }
      const answer = await dialog.showMessageBox(parent, { type: 'info', title: t('desktop.download.title'),
        message: t('desktop.download.complete', { name: path.basename(file) }), detail: file,
        buttons: [t('desktop.common.ok'), t('desktop.download.show_in_folder')], defaultId: 0, cancelId: 0, noLink: true });
      if (answer.response === 1) showItem(file);
    };
    isolated.on('will-download', (event, item) => {
      // Every file needs a location from the user; a page cannot stack up more questions.
      if (choosing) { event.preventDefault(); return; }
      choosing = item;
      downloads.add(item);
      item.setSaveDialogOptions({ title: t('desktop.download.title'), defaultPath: path.join(app.getPath('downloads'), path.basename(item.getFilename())) });
      item.on('updated', () => {
        if (choosing === item && item.getSavePath()) choosing = null;
        const total = item.getTotalBytes();
        if (!target.isDestroyed()) target.setProgressBar(total ? item.getReceivedBytes() / total : 2);
      });
      item.once('done', (_event, state) => {
        if (choosing === item) choosing = null;
        downloads.delete(item);
        if (!downloads.size) {
          if (target.isDestroyed()) clear();
          else target.setProgressBar(-1);
        }
        downloadDone(state, item.getSavePath()).catch(() => { /* The owner may close during the notice. */ });
      });
    });
    // Without a listener Electron sends the first certificate from the system store.
    const refuseCertificate = (event, source, _url, _list, callback) => {
      if (source !== contents) return;
      event.preventDefault();
      callback();
    };
    app.on('select-client-certificate', refuseCertificate);
    const close = () => { if (!target.isDestroyed()) target.destroy(); };
    owner.once('closed', close);
    target.once('closed', () => {
      if (current?.target === target) current = null;
      owner.removeListener('closed', close);
      app.removeListener('select-client-certificate', refuseCertificate);
      // A running download finishes first; quitting StandTerm stops it.
      if (!downloads.size) clear();
    });
    update();
    return { target, go };
  }

  return {
    open(raw) {
      if (!allowed(raw) || owner.isDestroyed()) return false;
      if (!current) current = openWindow();
      const { target, go } = current;
      go(raw);
      if (target.isMinimized()) target.restore();
      target.show();
      target.focus();
      return true;
    },
    close() { current?.target.close(); },
    window: () => current?.target || null,
  };
}

module.exports = { markFromInternet, allowedWebRequest, pointsToThisComputer, browserUserAgent, windowTitle, createWebBrowser };
