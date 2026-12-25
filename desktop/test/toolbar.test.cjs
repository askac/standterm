'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { EventEmitter } = require('node:events');

function fixture(platform = 'win32', locale = 'en') {
  let handler, requestFilter, permission, device, popup = 0, calls = 0, focused;
  const edits = [], actions = [];
  const sent = [];
  const contents = new EventEmitter();
  Object.assign(contents, { mainFrame: {}, isDestroyed: () => false, send: (_channel, value) => sent.push(value), setWindowOpenHandler: () => {},
    session: { setPermissionRequestHandler: fn => { permission = fn; }, setPermissionCheckHandler: () => {},
      setDevicePermissionHandler: fn => { device = fn; }, webRequest: { onBeforeRequest: fn => { requestFilter = fn; } } } });
  const win = new EventEmitter();
  Object.assign(win, { webContents: contents, getContentSize: () => [640, 480], contentView: { addChildView: () => {}, on: () => {} },
    isDestroyed: () => false, isVisible: () => true, isMinimized: () => false });
  focused = win;
  const core = { setBounds: bounds => { core.bounds = bounds; }, webContents: { focus: () => {}, isDestroyed: () => true } };
  const api = { exports: {} };
  const electron = { BrowserWindow: { getFocusedWindow: () => focused },
    ipcMain: { handle: (_name, fn) => { handler = fn; }, removeHandler: () => { handler = null; } },
    Menu: { getApplicationMenu: () => ({ getMenuItemById: () => ({ submenu: { popup: () => { popup++; } } }) }) } };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '..', 'toolbar.cjs'), 'utf8'), {
    require: name => name === 'electron' ? electron : require(name.startsWith('.') ? path.join(__dirname, '..', name) : name), module: api,
    __dirname: path.join(__dirname, '..'), process: { platform }, setInterval: () => 0, clearInterval: () => {},
  });
  const capture = { screenshot: async () => { calls++; }, start: async () => { calls++; },
    togglePause: async () => { calls++; }, stop: async () => { calls++; } };
  const toolbar = api.exports.installToolbar(win, core, capture, {
    refresh: async () => {}, edit: action => { edits.push(action); return true; },
    run: async action => { actions.push(action); return true; },
  }, locale);
  contents.mainFrame.url = toolbar.url;
  const event = { sender: contents, senderFrame: contents.mainFrame };
  return { invoke: (action, source = event) => handler(source, action), event, win, core, contents, toolbar,
    unfocus: () => { focused = null; }, refocus: () => { focused = win; win.emit('focus'); }, calls: () => calls, popup: () => popup, edits, actions, sent,
    filter: url => new Promise(resolve => requestFilter({ url }, resolve)),
    permission: () => new Promise(resolve => permission(contents, 'media', resolve)), device: () => device() };
}

test('only the bundled toolbar main frame can invoke fixed native capture/menu actions', async () => {
  const f = fixture();
  assert.equal(await f.invoke('record'), true);
  assert.equal(f.calls(), 1);
  assert.equal(await f.invoke('record', { sender: f.core.webContents, senderFrame: f.event.senderFrame }), false);
  assert.equal(await f.invoke('record', { sender: f.contents, senderFrame: { url: f.toolbar.url } }), false);
  assert.equal(await f.invoke('execute-code'), false);
  assert.equal(await f.invoke({ action: 'record' }), false);
  assert.equal(await f.invoke('menu:standterm'), true);
  assert.equal(await f.invoke('menu:unknown'), false);
  assert.equal(f.popup(), 1);
  f.unfocus();
  assert.equal(await f.invoke('record'), false);
  assert.equal(f.calls(), 1);
});

test('clipboard buttons use only fixed native edit commands from the trusted focused toolbar', async () => {
  const f = fixture();
  assert.equal(await f.invoke('copy-text'), true);
  assert.equal(await f.invoke('paste-text'), true);
  assert.deepEqual(f.edits, ['copy', 'paste']);
  assert.equal(await f.invoke('paste-text', { sender: f.core.webContents, senderFrame: f.event.senderFrame }), false);
  f.unfocus();
  assert.equal(await f.invoke('paste-text'), false);
  assert.deepEqual(f.edits, ['copy', 'paste']);
});

test('layout buttons accept only fixed actions from the focused toolbar', async () => {
  const f = fixture();
  for (const action of ['layout-full', 'layout-vertical', 'layout-horizontal']) {
    assert.equal(await f.invoke(action), true);
  }
  assert.deepEqual(f.actions, ['layoutFull', 'layoutVertical', 'layoutHorizontal']);
  assert.equal(await f.invoke('layout-unknown'), false);
  assert.equal(await f.invoke('layout-full', { sender: f.core.webContents, senderFrame: f.event.senderFrame }), false);
  f.unfocus();
  assert.equal(await f.invoke('layout-full'), false);
  assert.equal(f.actions.length, 3);
});

test('toolbar resource and permission boundaries are identical on Windows and macOS', async () => {
  for (const platform of ['win32', 'darwin']) {
    const f = fixture(platform);
    assert.equal((await f.filter(f.toolbar.url)).cancel, false);
    for (const file of ['messages.js', 'i18n.js']) assert.equal((await f.filter(new URL(file, f.toolbar.url).href)).cancel, false);
    for (const url of ['https://example.com/', 'http://127.0.0.1:5000/', 'file:///private.txt',
      new URL('language.cjs', f.toolbar.url).href, new URL('messages.js?locale=zh-TW', f.toolbar.url).href]) {
      assert.equal((await f.filter(url)).cancel, true);
    }
    assert.equal(await f.permission(), false);
    assert.equal(f.device(), false);
    assert.equal(f.core.bounds.y, 36);
    assert.equal(f.core.bounds.height, 444);
    f.contents.mainFrame.url = 'https://example.com/';
    assert.equal(await f.invoke('record'), false);
  }
});

test('toolbar readiness sends only a normalized locale alongside existing state', async () => {
  for (const [locale, expected] of [['en', 'en'], ['zh-TW', 'zh-TW'], ['../private', 'en']]) {
    const f = fixture('win32', locale);
    assert.equal(await f.invoke('ready'), true);
    assert.equal(f.sent[0].locale, expected);
    assert.equal(f.sent[0].state, 'idle');
    assert.equal(f.calls(), 0);
  }
});

test('a notice action runs only for the current notice and only from the trusted toolbar', async () => {
  const f = fixture();
  let revealed = 0;
  assert.equal(await f.invoke('notice-action'), false);
  await f.toolbar.notifyWhenFocused('Downloaded a.txt', () => { revealed++; });
  assert.deepEqual([f.sent.at(-1).notice, f.sent.at(-1).noticeAction, f.sent.at(-1).error], ['Downloaded a.txt', true, false]);
  assert.equal(await f.invoke('notice-action', { sender: f.core.webContents, senderFrame: f.event.senderFrame }), false);
  assert.equal(await f.invoke('notice-action'), true);
  assert.equal(revealed, 1);
  await f.toolbar.notify('Copied.');
  assert.equal(f.sent.at(-1).noticeAction, false);
  assert.equal(await f.invoke('notice-action'), false);
  assert.equal(revealed, 1);
});

test('background results wait for focus and show the latest one', async () => {
  const f = fixture();
  f.unfocus();
  const before = f.sent.length, runs = [];
  await f.toolbar.notifyWhenFocused('Downloaded a.txt', () => runs.push('a'));
  await f.toolbar.notifyWhenFocused('Downloaded b.txt', () => runs.push('b'));
  assert.equal(f.sent.length, before);
  f.refocus();
  assert.equal(f.sent.length, before + 1);
  assert.equal(f.sent.at(-1).notice, 'Downloaded b.txt');
  assert.equal(await f.invoke('notice-action'), true);
  assert.deepEqual(runs, ['b']);
  f.refocus();
  assert.equal(f.sent.length, before + 1);
});

test('toolbar actions and window activation return the keyboard to the Core page', async () => {
  for (const [documentFocused, coreFocused, expected] of [
    [true, true, ['core']],
    // Electron can count Core as focused after a page dialog while its document is not.
    [false, true, ['core', 'toolbar', 'core']],
    [false, false, ['core']],
  ]) {
    const f = fixture(), focused = [];
    f.win.isFocused = () => true;
    f.contents.focus = () => focused.push('toolbar');
    Object.assign(f.core.webContents, { isDestroyed: () => false, isFocused: () => coreFocused,
      focus: () => focused.push('core'), executeJavaScript: async () => documentFocused });
    for (const act of [() => f.invoke('focus'), () => f.invoke('record'), () => f.win.emit('focus')]) {
      focused.length = 0;
      await act();
      await new Promise(setImmediate);
      assert.deepEqual(focused, expected);
    }
  }
});
