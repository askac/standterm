'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { BrowserWindow, dialog } = require('electron');
const { createWebBrowser } = require('../web-browser.cjs');
const { t } = require('../i18n.js').create('en');

const SITE = 'https://web-window.test';

async function until(check, label) {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (await check()) return;
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  throw new Error(`Web window smoke timed out: ${label}`);
}

async function run(owner, origin, contents) {
  let hits = 0;
  const local = http.createServer((_request, response) => { hits++; response.end('local'); });
  await new Promise(resolve => local.listen(0, '127.0.0.1', resolve));
  const localUrl = `http://127.0.0.1:${local.address().port}/`;
  const originalDialog = dialog.showMessageBox;
  const notices = [];
  const external = [];
  dialog.showMessageBox = async (_window, options) => { notices.push(options); return { response: 0 }; };
  const agents = [];
  const shown = [];
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'standterm-web-'));
  const saved = path.join(folder, 'a.bin');
  let release;
  const browser = createWebBrowser({ owner, origin, openExternal: async url => external.push(url), copyText: () => {}, showItem: file => shown.push(file),
    // The pages come from this process, so the check needs no network.
    prepareSession: isolated => {
      // Choosing the path here keeps the native save dialog out of the check.
      isolated.on('will-download', (_event, item) => item.setSavePath(item.getURL().endsWith('/slow') ? path.join(folder, 'slow.bin') : saved));
      isolated.resolveHost = async host => ({ endpoints: [{ address: host === 'points-here.test' ? '127.0.0.1' : '203.0.113.5' }] });
      isolated.protocol.handle('https', request => {
        const url = new URL(request.url);
        agents.push(request.headers.get('user-agent'));
        if (url.pathname === '/slow') {
          return new Response(new ReadableStream({ start(stream) {
            stream.enqueue(new Uint8Array(4096));
            release = () => { stream.enqueue(new Uint8Array(4096)); stream.close(); };
          } }), { headers: { 'content-type': 'application/octet-stream', 'content-disposition': 'attachment' } });
        }
        if (url.pathname === '/file') {
          return new Response('data', { headers: { 'content-type': 'application/octet-stream', 'content-disposition': 'attachment; filename="a.bin"' } });
        }
        return new Response(`<!doctype html><title>${url.pathname}</title><p>page</p>`, { headers: { 'content-type': 'text/html' } });
      });
    } });
  try {
    assert.equal(browser.open(`${origin}/`), false);
    assert.equal(browser.open('file:///C:/Windows/win.ini'), false);
    assert.equal(browser.window(), null);

    assert.equal(browser.open(`${SITE}/one`), true);
    const win = browser.window();
    const page = win.webContents;
    const evaluate = code => page.executeJavaScript(code, true);
    await until(() => win.getTitle() === `${SITE} - /one`, 'first page');
    assert.notEqual(page.session, contents.session);
    assert.equal(page.session.isPersistent(), false);
    const prefs = page.getLastWebPreferences();
    assert.deepEqual([prefs.sandbox, prefs.contextIsolation, prefs.nodeIntegration, prefs.preload], [true, true, false, undefined]);
    assert.deepEqual(await evaluate("[typeof require, typeof process, typeof window.standtermUi, typeof window.desktopToolbar]"),
      ['undefined', 'undefined', 'undefined', 'undefined']);
    assert.ok(agents.length && agents.every(value => !/standterm|electron/i.test(value)), agents[0]);

    // Neither Core nor another local service receives a request.
    for (const target of [localUrl, `${origin}/`]) {
      assert.equal(await evaluate(`fetch(${JSON.stringify(target)}, { mode: 'no-cors' }).then(() => 'sent', () => 'blocked')`), 'blocked');
    }
    await evaluate(`new Promise(done => { const image = new Image(); image.onerror = image.onload = done; image.src = ${JSON.stringify(localUrl)}; }).then(() => 1)`);
    assert.equal(await evaluate('Notification.requestPermission()'), 'denied');

    const windows = BrowserWindow.getAllWindows().length;
    await evaluate(`window.open('${SITE}/two', '_blank'); 1`);
    await until(() => page.getURL() === `${SITE}/two`, 'new-window link in the same window');
    assert.equal(BrowserWindow.getAllWindows().length, windows);
    await until(() => page.navigationHistory.canGoBack(), 'history');

    assert.equal(notices.length, 0);
    await evaluate(`location.href = ${JSON.stringify(localUrl)}; 1`);
    await until(() => notices.length === 1, 'local address notice');
    assert.equal(notices[0].message, t('desktop.external_browser.blocked'));
    assert.equal(page.getURL(), `${SITE}/two`);
    await evaluate(`location.href = '${SITE}/file'; 1`);
    await until(() => notices.length === 2, 'download notice');
    assert.equal(notices[1].message, t('desktop.download.complete', { name: 'a.bin' }));
    assert.equal(notices[1].detail, saved);
    assert.equal(fs.readFileSync(saved, 'utf8'), 'data');
    if (process.platform === 'win32') assert.match(fs.readFileSync(`${saved}:Zone.Identifier`, 'utf8'), /ZoneId=3/);
    assert.equal(page.getURL(), `${SITE}/two`);
    assert.deepEqual(shown, []);
    // A public name for this computer is stopped before any connection.
    const failures = [];
    page.on('did-fail-load', (_event, code) => failures.push(code));
    browser.open('http://points-here.test/');
    await until(() => failures.includes(-20), 'public name for this computer');
    await until(() => notices.length === 3, 'failed page notice');
    assert.equal(notices[2].message, t('desktop.web.failed'));
    browser.open(`${SITE}/two`);
    await until(() => win.getTitle() === `${SITE} - /two`, 'page after a failure');
    assert.equal(hits, 0, 'A web page reached a service on this computer');
    assert.deepEqual(external, []);

    await evaluate("document.cookie = 'fixture=1'; window.onbeforeunload = () => 'stay'; 1");
    assert.equal((await contents.session.cookies.get({ name: 'fixture' })).length, 0);
    browser.window().focus();
    await until(() => browser.window().isFocused(), 'web window focus');
    browser.close();
    await until(() => browser.window() === null, 'window closed');
    await until(() => owner.isFocused(), 'main window focus after the web window closed');
    browser.open(`${SITE}/three`);
    await until(() => browser.window().getTitle() === `${SITE} - /three`, 'reopened window');
    assert.deepEqual(await browser.window().webContents.session.cookies.get({}), []);
    // A download outlives its window and reports to the main window.
    await browser.window().webContents.executeJavaScript(`location.href = '${SITE}/slow'; 1`);
    await until(() => release && fs.readdirSync(folder).length > 1, 'slow download');
    browser.close();
    await until(() => browser.window() === null, 'second window closed');
    const before = notices.length;
    release();
    await until(() => notices.length === before + 1, 'download after the window closed');
    assert.equal(notices.at(-1).message, t('desktop.download.complete', { name: 'slow.bin' }));
    assert.equal(fs.statSync(path.join(folder, 'slow.bin')).size, 8192);
  } finally {
    dialog.showMessageBox = originalDialog;
    browser.window()?.destroy();
    local.close();
    fs.rmSync(folder, { recursive: true, force: true });
  }
  owner.show(); owner.focus();
  console.log('Desktop web window smoke: isolated session, local address blocking, single window, downloads and cleanup passed.');
}

module.exports = { run };
