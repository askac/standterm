'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { app, BrowserWindow, Menu, clipboard, dialog } = require('electron');

async function run(win, contents, browserAccess) {
  const evaluate = script => contents.executeJavaScript(script, true);
  const until = async (check, stage) => {
    const deadline = Date.now() + 15000;
    while (!await check()) {
      if (Date.now() > deadline) throw new Error(`Desktop toolbar smoke timed out: ${stage}; ${JSON.stringify({
        visible: win.isVisible(), minimized: win.isMinimized(), focused: win.isFocused(),
        expectedWindow: win.id, focusedWindow: BrowserWindow.getFocusedWindow()?.id,
      })}`);
      await new Promise(resolve => setTimeout(resolve, 50));
    }
  };
  const menu = Menu.getApplicationMenu();
  assert.deepEqual(menu.items.map(item => item.id), ['standterm', 'edit', 'agent-menu', 'view', 'help']);
  assert.deepEqual(await win.webContents.executeJavaScript(`({
    menusHidden: document.getElementById('menus').hidden,
    hasTitle: !!document.getElementById('mac-title'),
  })`), { menusHidden: process.platform === 'darwin', hasTitle: false });
  assert.notEqual(win.webContents.session, contents.session);
  assert.equal(win.webContents.backgroundThrottling, false);
  assert.deepEqual(await win.webContents.session.cookies.get({}), []);
  assert.equal(await evaluate('typeof window.desktopToolbar'), 'undefined');
  assert.equal(contents.getLastWebPreferences().preload, undefined);
  assert.equal(await win.webContents.executeJavaScript('typeof require'), 'undefined');
  assert.equal(await win.webContents.executeJavaScript("window.desktopToolbar.invoke('unknown')"), false);
  assert.equal(await win.webContents.executeJavaScript("fetch('https://example.com').then(() => false, () => true)"), true);
  await until(() => evaluate('window.standtermUi?.snapshot().ready === true'), 'Core ready');
  assert.equal(await evaluate('innerHeight'), win.getContentSize()[1] - 36, 'initial Core bounds must exclude the Desktop toolbar');
  const copied = [];
  const originalCopy = clipboard.writeText;
  const originalDialog = dialog.showMessageBox;
  clipboard.writeText = value => copied.push(value);
  dialog.showMessageBox = async () => ({ response: 1 });
  try {
    assert.equal(await browserAccess.run('copy-token'), true, 'native access-token retrieval must use the authenticated Core session');
    assert.equal(await browserAccess.run('copy-auth'), true, 'native browser authorization must pass the launcher check');
    assert.equal(copied.length, 2);
    const auth = new URL(copied[1]);
    assert.ok(auth.searchParams.get('token') === copied[0]);
    assert.ok(auth.searchParams.get('authorize'));
    assert.equal(auth.origin, new URL(contents.getURL()).origin);
  } finally { clipboard.writeText = originalCopy; dialog.showMessageBox = originalDialog; }
  const originalSize = win.getSize();
  if (win.isMinimized()) win.restore();
  win.show(); win.moveTop(); win.focus(); contents.focus();
  await until(() => BrowserWindow.getFocusedWindow() === win, 'main focus');
  // Exercise native routing with spies, never the operator's OS clipboard.
  const originalNativeCopy = contents.copy, originalNativePaste = contents.paste;
  const edits = [];
  contents.copy = () => edits.push('copy');
  contents.paste = () => edits.push('paste');
  try {
    assert.equal(await win.webContents.executeJavaScript("window.desktopToolbar.invoke('copy-text')"), true);
    assert.equal(await win.webContents.executeJavaScript("window.desktopToolbar.invoke('paste-text')"), true);
    assert.deepEqual(edits, ['copy', 'paste']);
    assert.equal(await win.webContents.executeJavaScript("getComputedStyle(document.querySelector('#menus button')).userSelect"), 'none');
  } finally { contents.copy = originalNativeCopy; contents.paste = originalNativePaste; }
  const originalRead = clipboard.readText;
  let reads = 0, prompts = 0;
  clipboard.readText = async () => { reads++; return ':\n:'; };
  dialog.showMessageBox = async () => { prompts++; return { response: 1 }; };
  try {
    await evaluate("document.getElementById('paste-option').click()");
    await until(() => evaluate("document.getElementById('paste-review-modal').classList.contains('open')"), 'native context paste review');
    assert.equal(reads, 1);
    assert.equal(prompts, 1);
    assert.equal(await evaluate("document.getElementById('paste-review-preview').value"), ':\n:');
    await evaluate("document.getElementById('paste-review-cancel').click()");
    await until(() => evaluate('window.standtermUi.contextPasteRequest() === null'), 'context paste cleared');
    assert.equal(await evaluate("navigator.clipboard.readText().then(() => 'granted', () => 'denied')"), 'denied');
    assert.equal(reads, 1, 'background renderer reads must not access the OS clipboard');
    assert.equal(prompts, 1, 'background renderer reads without a target must not prompt');
  } finally { clipboard.readText = originalRead; dialog.showMessageBox = originalDialog; }
  console.log('Desktop clipboard smoke: toolbar routing, one-time context consent, denied background reads and multi-line review passed (mocked OS clipboard).');
  await until(() => menu.getMenuItemById('ui-settings').enabled, 'Settings enabled');
  menu.getMenuItemById('ui-settings').click();
  await until(() => evaluate("document.getElementById('settings-modal').classList.contains('open')"), 'Settings opened');
  await evaluate("document.getElementById('settings-close').click()");
  const original = await evaluate('window.terminalTest.getTerminalTabsState().tabs.length');
  await until(() => win.webContents.executeJavaScript(`['layout-vertical', 'layout-horizontal'].every(id => document.getElementById(id).disabled === ${original < 2})`), 'initial split availability');
  await until(() => menu.getMenuItemById('ui-newTab').enabled, 'New Tab enabled');
  menu.getMenuItemById('ui-newTab').click();
  await until(async () => await evaluate('window.terminalTest.getTerminalTabsState().tabs.length') === original + 1, 'New Tab created');
  await until(() => win.webContents.executeJavaScript("['layout-vertical', 'layout-horizontal'].every(id => !document.getElementById(id).disabled)"), 'split enabled for multiple tabs');
  for (const [action, expected] of [['layout-vertical', 'columns'], ['layout-horizontal', 'rows'], ['layout-full', 'single']]) {
    assert.equal(await win.webContents.executeJavaScript(`window.desktopToolbar.invoke(${JSON.stringify(action)})`), true);
    await until(async () => await evaluate('window.standtermUi.snapshot().layout') === expected, `layout ${expected}`);
    assert.equal(await evaluate('document.querySelectorAll(".terminal-pane.split-pane").length'), expected === 'single' ? 0 : original + 1);
    assert.equal(await win.webContents.executeJavaScript(`document.querySelector('[data-layout="${expected}"]').getAttribute('aria-pressed')`), 'true');
  }
  assert.equal(await evaluate("window.standtermUi.run('closeTab', 'wrong-target')"), false);
  const other = new BrowserWindow({ width: 300, height: 200, show: false,
    webPreferences: { sandbox: true, nodeIntegration: false, contextIsolation: true } });
  try {
    await other.loadURL('data:text/html,<p>Auxiliary window focus fixture</p>');
    other.show(); other.focus();
    await until(() => BrowserWindow.getFocusedWindow() === other, 'auxiliary focus');
    menu.getMenuItemById('ui-closeTab').click();
    await new Promise(resolve => setTimeout(resolve, 100));
    assert.equal(await evaluate('window.terminalTest.getTerminalTabsState().tabs.length'), original + 1);
  } finally { other.destroy(); }
  win.focus(); contents.focus();
  await until(() => BrowserWindow.getFocusedWindow() === win, 'restored main focus');
  await until(() => menu.getMenuItemById('ui-closeTab').enabled, 'Close Tab enabled');
  // Connected tabs ask before closing; a native prompt would block this smoke.
  await evaluate('window.smokeConfirm = window.confirm; window.confirm = () => true; void 0');
  assert.equal(await win.webContents.executeJavaScript("window.desktopToolbar.invoke('layout-vertical')"), true);
  menu.getMenuItemById('ui-closeTab').click();
  await until(async () => await evaluate('window.terminalTest.getTerminalTabsState().tabs.length') === original, 'Tab closed');
  if (original > 1) assert.equal(await evaluate('window.standtermUi.snapshot().layout'), 'columns');
  for (let remaining = original; remaining > 1; remaining--) {
    menu.getMenuItemById('ui-closeTab').click();
    await until(async () => await evaluate('window.terminalTest.getTerminalTabsState().tabs.length') === remaining - 1, 'Close remaining tab');
  }
  await evaluate('window.confirm = window.smokeConfirm; delete window.smokeConfirm');
  assert.equal(await evaluate('window.standtermUi.snapshot().layout'), 'single');
  await until(() => win.webContents.executeJavaScript(`['layout-vertical', 'layout-horizontal'].every(id => document.getElementById(id).disabled)
    && document.getElementById('layout-full').getAttribute('aria-pressed') === 'true'`), 'single tab restores Full toolbar');
  assert.equal(await win.webContents.executeJavaScript("window.desktopToolbar.invoke('layout-vertical')"), false);
  console.log('Desktop layout smoke: split availability, multiple-tab layouts and automatic Full on the last tab passed.');
  win.setSize(640, 600);
  await new Promise(resolve => setTimeout(resolve, 300));
  assert.equal(await evaluate(`['new-tab-btn', 'agent-toggle-btn', 'sftp-status-btn', 'quick-settings'].every(id => {
    const element = document.getElementById(id);
    if (element.hidden) return true;
    const bounds = element.getBoundingClientRect();
    return bounds.width > 0 && bounds.x >= 0 && bounds.right <= innerWidth && bounds.top >= 0;
  })`), true);
  assert.equal(await evaluate("document.querySelector('#status-bar #new-tab-btn, #status-bar #quick-settings, #status-bar #agent-pause-btn') === null"), true);
  assert.equal(await evaluate('innerHeight'), win.getContentSize()[1] - 36);
  assert.equal(await win.webContents.executeJavaScript(`
    [...document.querySelectorAll('#edit-tools button, #layout-tools button, #capture-tools button')].filter(el => !el.hidden).every(el => {
      const bounds = el.getBoundingClientRect(); return bounds.x >= 0 && bounds.right <= innerWidth;
    })`), true, 'clipboard, layout and capture controls must fit a narrow window');
  const outputRoot = app.isPackaged ? app.getPath('temp') : path.join(__dirname, '..', 'dist', 'artifacts');
  await fs.mkdir(outputRoot, { recursive: true });
  const directory = await fs.mkdtemp(path.join(outputRoot, 'toolbar-smoke-'));
  const screenshotCss = await contents.insertCSS('#debug-hud, #policy-debug-panel, #payload-log { display: none !important; }');
  console.log('Desktop toolbar smoke: capturing the Core preview.');
  try {
    await fs.writeFile(path.join(directory, 'core.png'), (await contents.capturePage()).toPNG(), { flag: 'wx' });
  } catch (error) {
    console.error('Core preview state:', JSON.stringify({ visible: win.isVisible(), focused: win.isFocused(),
      minimized: win.isMinimized(), page: await evaluate('({visibility:document.visibilityState,width:innerWidth,height:innerHeight})') }));
    throw error;
  }
  console.log('Desktop toolbar smoke: capturing the toolbar preview.');
  await fs.writeFile(path.join(directory, 'toolbar.png'), (await win.webContents.capturePage({ x: 0, y: 0, width: win.getContentSize()[0], height: 36 })).toPNG(), { flag: 'wx' });
  await contents.removeInsertedCSS(screenshotCss);
  win.setSize(...originalSize);
  if (process.platform === 'darwin') {
    const toolbar = script => win.webContents.executeJavaScript(script);
    const visible = () => toolbar("document.getElementById('notice-area').classList.contains('visible')");
    const background = new BrowserWindow({ width: 300, height: 200, show: false,
      webPreferences: { sandbox: true, nodeIntegration: false, contextIsolation: true } });
    const originalNoticeCopy = clipboard.writeText;
    try {
      await background.loadURL('data:text/html,<p>Background timer fixture</p>');
      background.show(); background.focus();
      await until(() => BrowserWindow.getFocusedWindow() === background, 'background timer focus');
      await until(async () => !await visible()
        && await toolbar("document.getElementById('notice').textContent") === '', 'previous notice cleared');
      for (const [error, minimumMs] of [[false, 4900], [true, 9900]]) {
        clipboard.writeText = () => {
          if (error) throw new Error('Isolated clipboard failure.');
        };
        const started = Date.now();
        assert.equal(await browserAccess.run('copy-token'), !error);
        await until(visible, 'notice visible');
        assert.equal(await toolbar("document.getElementById('notice-area').classList.contains('error')"), error);
        await until(async () => !await visible(), 'notice fade');
        assert.ok(Date.now() - started >= minimumMs, 'notice must not disappear early');
        await until(async () => await toolbar("document.getElementById('notice').textContent") === '', 'notice text cleared');
      }
    } finally { clipboard.writeText = originalNoticeCopy; background.destroy(); }
    win.focus(); contents.focus();
    await until(() => BrowserWindow.getFocusedWindow() === win, 'focus after background notices');
    const layout = await toolbar(`({
      scale: devicePixelRatio, width: innerWidth,
      reducedMotion: matchMedia('(prefers-reduced-motion: reduce)').matches,
      transition: getComputedStyle(document.getElementById('notice-area')).transitionDuration,
      controlsFit: [...document.querySelectorAll('#edit-tools button, #capture-tools button')].filter(element => !element.hidden).every(element => {
        const bounds = element.getBoundingClientRect(); return bounds.x >= 0 && bounds.right <= innerWidth;
      }),
    })`);
    assert.ok(layout.controlsFit);
    assert.ok(layout.scale >= 1);
    if (layout.reducedMotion) assert.equal(layout.transition, '0s');
    console.log(`macOS toolbar renderer: native menu, background five/ten-second notices and wide layout passed; ${JSON.stringify(layout)}`);
  }
  const originalLanguage = await evaluate('window.standtermUi.snapshot().uiLanguage');
  const originalTerminal = await evaluate('window.standtermUi.snapshot().terminalId');
  await evaluate('window.desktopLocaleSmokeSentinel = true');
  // Decline the offered reload: it opens a native dialog that would block this check.
  await evaluate('window.confirm = () => { window.localeReloadOffers = (window.localeReloadOffers || 0) + 1; return false; }; true');
  assert.ok(!Menu.getApplicationMenu().getMenuItemById('desktop-language'));
  for (const locale of [originalLanguage === 'en' ? 'zh-TW' : 'en', originalLanguage]) {
    const { t } = require('../i18n.js').create(locale);
    await until(() => Menu.getApplicationMenu().getMenuItemById('ui-settings').enabled, 'localized Settings enabled');
    Menu.getApplicationMenu().getMenuItemById('ui-settings').click();
    await until(() => evaluate("document.getElementById('settings-modal').classList.contains('open')"), 'language Settings opened');
    await evaluate(`document.getElementById('pref-uiLanguage').value = ${JSON.stringify(locale)}`);
    assert.notEqual(await evaluate('window.standtermUi.snapshot().uiLanguage'), locale, 'unsaved dropdown must not change Desktop');
    await evaluate("document.getElementById('settings-save').click()");
    await until(async () => await win.webContents.executeJavaScript('document.documentElement.lang') === locale, 'Desktop locale synchronized');
    assert.equal(Menu.getApplicationMenu().getMenuItemById('ui-settings').label, t('desktop.menu.settings'));
    assert.equal(browserAccess.menu.label, t('desktop.browser_access.menu'));
    assert.equal(await evaluate('window.desktopLocaleSmokeSentinel'), true, 'locale synchronization reloaded Core');
    assert.equal(await evaluate('window.standtermUi.snapshot().terminalId'), originalTerminal);
    assert.deepEqual(JSON.parse(await fs.readFile(path.join(app.getPath('userData'), 'language.json'), 'utf8')), { version: 1, locale });
  }
  // Returning to the page's own language needs no reload.
  assert.equal(await evaluate('window.localeReloadOffers'), 1);
  console.log('Desktop locale smoke: saved Core Settings update native menus, toolbar and startup cache without reloading Core.');
  console.log(`Desktop toolbar smoke: isolated SVG toolbar, focus guards, native Settings/tab actions and compact layout passed (${directory}).`);
}

module.exports = { run };
