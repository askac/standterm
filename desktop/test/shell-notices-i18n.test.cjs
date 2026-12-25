'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { create } = require('../i18n.js');

// Run the actual main-process callbacks without launching Core or a native window.
const source = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');
const portOptions = source.match(/  const handoff = await startWithPort\(([\s\S]*?\n  })\);/)[1];
const downloadRegistration = source.match(/  installFloatingWindows\(win,[\s\S]*?\n  }\);/)[0];

test('localized port prompts preserve numeric choices and structured reasons', async () => {
  for (const locale of ['en', 'zh-TW']) for (const response of [0, 1, 2]) {
    const { t } = create(locale);
    const dialogs = [];
    const options = vm.runInNewContext('(' + portOptions + ')', {
      settingsPath: 'fixture', t, mode: 'windows', MODES: { windows: 'Windows' },
      process: { platform: 'linux' }, smoke: false,
      launchBackend: () => assert.fail('Unexpected launch'), prepared: null,
      verifyBackend: () => assert.fail('Unexpected verify'), stopBackend: () => assert.fail('Unexpected stop'),
      diagnostics: { write() {} },
      dialog: { showMessageBox: async options => { dialogs.push(options); return { response }; } },
    });
    assert.equal(options.t, t);
    for (const [reason, key] of [[undefined, 'confirm_in_use'], ['host_permission_denied', 'confirm_permission'],
      ['host_address_in_use', 'confirm_host_in_use'], ['is reserved or denied by Windows', 'confirm_in_use']]) {
      assert.equal(await options.confirm(51000, 51001, reason), ['cancel', 'once', 'remember'][response]);
      const notice = dialogs.at(-1);
      assert.equal(notice.message, t(`desktop.port.${key}`, { port: 51000, candidate: 51001 }));
      assert.deepEqual(Array.from(notice.buttons), [t('desktop.common.cancel'), t('desktop.port.use_once'), t('desktop.port.use_and_remember')]);
      assert.equal(notice.defaultId, 0);
      assert.equal(notice.cancelId, 0);
    }
  }
});

function downloadFixture(locale, reject = false) {
  const { t } = create(locale);
  const dialogs = [], notices = [], reveals = [], events = [];
  const owner = {};
  let callback;
  vm.runInNewContext(downloadRegistration, {
    t, win: {}, handoff: { origin: 'http://127.0.0.1:51000' }, openExternal() {}, contents: {}, path: path.win32,
    installFloatingWindows: (_win, _origin, _open, _contents, done) => { callback = done; },
    toolbar: { notifyWhenFocused: async (message, action) => { notices.push({ message, action }); } },
    dialog: { showMessageBox: async (target, options) => {
      assert.equal(target, owner);
      dialogs.push(options);
      if (reject) throw new Error('Private dialog failure');
      return { response: 0 };
    } },
    shell: { showItemInFolder: value => reveals.push(value) },
    diagnostics: { write: value => events.push(value) },
  });
  return { t, dialogs, notices, reveals, events,
    send: async result => { callback(result, owner); await new Promise(setImmediate); } };
}

test('completed downloads use a toolbar notice whose button reveals the native path', async () => {
  const rawPath = 'C:\\Downloads\\<file> {path}.txt';
  for (const locale of ['en', 'zh-TW']) {
    const f = downloadFixture(locale);
    await f.send({ state: 'completed', path: rawPath });
    assert.deepEqual(f.dialogs, []);
    assert.equal(f.notices.length, 1);
    assert.equal(f.notices[0].message, f.t('desktop.download.complete', { name: '<file> {path}.txt' }));
    assert.deepEqual(f.reveals, []);
    f.notices[0].action();
    assert.deepEqual(f.reveals, [rawPath]);
  }
});

test('unconfirmed downloads keep a dialog and never offer a path', async () => {
  for (const locale of ['en', 'zh-TW']) for (const result of [{ state: 'completed', path: '' },
    { state: 'interrupted', path: 'C:\\Downloads\\partial.txt' }]) {
    const f = downloadFixture(locale);
    await f.send(result);
    assert.equal(f.dialogs.length, 1);
    assert.equal(f.dialogs[0].type, 'warning');
    assert.equal(f.dialogs[0].message, f.t('desktop.download.incomplete'));
    assert.equal(f.dialogs[0].detail, f.t('desktop.download.retry'));
    assert.equal(f.dialogs[0].buttons.length, 1);
    assert.deepEqual([f.notices, f.reveals, f.events], [[], [], []]);
  }
});

test('a failed download dialog is recorded without retrying the operation', async () => {
  const f = downloadFixture('zh-TW', true);
  await f.send({ state: 'interrupted', path: 'C:\\Downloads\\secret.txt' });
  assert.equal(f.dialogs.length, 1);
  assert.deepEqual(f.reveals, []);
  assert.deepEqual(f.events, ['download_notice_failed']);
});
