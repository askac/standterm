'use strict';

const { ipcMain, Menu, BrowserWindow } = require('electron');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { normalizeLocale } = require('./i18n.js');

const TOOLBAR_HEIGHT = 36;
const TOOLBAR_URL = pathToFileURL(path.join(__dirname, 'toolbar.html')).href;
const TOOLBAR_ASSETS = ['toolbar.html', 'toolbar.js', 'toolbar.css', 'messages.js', 'i18n.js'].map(file => pathToFileURL(path.join(__dirname, file)).href);
const TOOLBAR_MENUS = ['standterm', 'edit', 'agent-menu', 'view', 'help'];

function installToolbar(win, coreView, capture, commands, locale = 'en') {
  const contents = win.webContents;
  let state = { mac: process.platform === 'darwin', state: 'idle', label: '', locale: normalizeLocale(locale) };
  let noticeId = 0;
  let noticeAction = null;
  let waitingNotice = null;
  let layoutRefreshing = false;
  const send = value => {
    state = { ...state, ...value };
    if (!contents.isDestroyed() && contents.mainFrame.url === TOOLBAR_URL) contents.send('standterm-toolbar-state', state);
  };
  const notify = async (notice, error = false, onAction = null, actionLabel = null) => {
    noticeAction = onAction;
    send({ notice, error, noticeAction: !!onAction, noticeActionLabel: actionLabel, noticeId: ++noticeId });
  };
  // Notices expire, so results of background work wait until the user is back in StandTerm.
  const notifyWhenFocused = (notice, onAction, actionLabel = null) => {
    if (BrowserWindow.getFocusedWindow()) return notify(notice, false, onAction, actionLabel);
    if (!waitingNotice) win.once('focus', () => {
      const waiting = waitingNotice;
      waitingNotice = null;
      void notify(waiting.notice, false, waiting.onAction, waiting.actionLabel);
    });
    waitingNotice = { notice, onAction, actionLabel };
    return Promise.resolve();
  };
  const refreshLayout = async () => {
    if (layoutRefreshing || !commands.snapshot) return;
    layoutRefreshing = true;
    try {
      const snapshot = await commands.snapshot();
      send({ terminalLayout: ['single', 'columns', 'rows'].includes(snapshot?.layout) ? snapshot.layout : 'single',
        layoutAvailable: snapshot?.actions?.layoutFull === true,
        splitLayoutAvailable: snapshot?.actions?.layoutVertical === true && snapshot?.actions?.layoutHorizontal === true });
    } finally { layoutRefreshing = false; }
  };
  const layoutTimer = setInterval(() => { void refreshLayout(); }, 750);
  const layout = () => {
    if (win.isDestroyed()) return;
    const [width, height] = win.getContentSize();
    coreView.setBounds({ x: 0, y: TOOLBAR_HEIGHT, width, height: Math.max(0, height - TOOLBAR_HEIGHT) });
  };
  win.contentView.addChildView(coreView);
  const focusCore = () => {
    const core = coreView.webContents;
    if (core.isDestroyed()) return;
    core.focus();
    // After a page dialog Electron can count Core as focused while its document is not, and
    // then ignores focus(). The answer arrives once the page runs again; moving away first works.
    core.executeJavaScript('document.hasFocus()').then(focused => {
      if (focused || win.isDestroyed() || core.isDestroyed() || !win.isFocused() || !core.isFocused()) return;
      contents.focus();
      core.focus();
    }).catch(() => { /* The page was replaced or closed. */ });
  };
  // Restore Core's editing target when the native window becomes active.
  win.on('focus', focusCore);
  win.on('resize', layout);
  win.contentView.on('bounds-changed', layout);
  layout();
  contents.session.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  contents.session.setPermissionCheckHandler(() => false);
  contents.session.setDevicePermissionHandler(() => false);
  contents.session.webRequest.onBeforeRequest((details, callback) => callback({ cancel: !TOOLBAR_ASSETS.includes(details.url) }));
  contents.setWindowOpenHandler(() => ({ action: 'deny' }));
  for (const event of ['will-navigate', 'will-frame-navigate', 'will-redirect', 'will-attach-webview']) {
    contents.on(event, event => event.preventDefault());
  }
  ipcMain.handle('standterm-toolbar-action', async (event, action) => {
    if (event.sender !== contents || event.senderFrame !== contents.mainFrame
        || event.senderFrame.url !== TOOLBAR_URL || typeof action !== 'string' || win.isDestroyed()) return false;
    if (action === 'ready') { send(state); await refreshLayout(); return true; }
    if (BrowserWindow.getFocusedWindow() !== win || !win.isVisible() || win.isMinimized()) return false;
    // A click moved keyboard focus to the toolbar, which has nothing to type into.
    focusCore();
    if (action === 'focus') return true;
    if (action.startsWith('menu:')) {
      const id = action.slice(5);
      if (!TOOLBAR_MENUS.includes(id)) return false;
      await commands.refresh();
      if (win.isDestroyed() || BrowserWindow.getFocusedWindow() !== win) return false;
      coreView.webContents.focus();
      Menu.getApplicationMenu()?.getMenuItemById(id)?.submenu?.popup({ window: win });
      return true;
    }
    switch (action) {
      case 'notice-action': if (!noticeAction) return false; noticeAction(); return true;
      case 'copy-text': return commands.edit('copy');
      case 'paste-text': return commands.edit('paste');
      case 'layout-full':
      case 'layout-vertical':
      case 'layout-horizontal': {
        const command = { 'layout-full': 'layoutFull', 'layout-vertical': 'layoutVertical',
          'layout-horizontal': 'layoutHorizontal' }[action];
        const result = await commands.run(command);
        await refreshLayout();
        if (result && !coreView.webContents.isDestroyed()) coreView.webContents.focus();
        return result;
      }
      case 'screenshot-file': await capture.screenshot('file'); break;
      case 'screenshot-clipboard': await capture.screenshot('clipboard'); break;
      case 'record': await capture.start(); break;
      case 'pause-recording': await capture.togglePause(); break;
      case 'stop-recording': await capture.stop(); break;
      default: return false;
    }
    return true;
  });
  win.once('closed', () => {
    clearInterval(layoutTimer);
    ipcMain.removeHandler('standterm-toolbar-action');
    if (!coreView.webContents.isDestroyed()) coreView.webContents.close();
  });
  return { send, layout, url: TOOLBAR_URL, notify, notifyWhenFocused };
}

module.exports = { installToolbar, TOOLBAR_URL, TOOLBAR_HEIGHT };
