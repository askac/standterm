'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { parseTag, compareVersions, newestRelease, createUpdates, releasePage, RELEASES_URL } = require('../updates.cjs');
const { createPreferences } = require('../preferences.cjs');
const { helpMenu } = require('../help-menu.cjs');
const { create } = require('../i18n.js');

const SETUP = 'win32-x64-Setup.exe';
const release = (label, extra = {}) => ({ tag_name: `desktop-v${label}`, draft: false, prerelease: true,
  assets: [{ name: `StandTerm-Desktop-${label}-${SETUP}` }], ...extra });
const DAY = 24 * 60 * 60 * 1000;

function fixture({ releases = [], current = { desktop: '0.6.0-dev', core: '2.19.0' }, platform = 'win32', arch = 'x64', settings = {} } = {}) {
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'standterm-updates-')), 'desktop-settings.json');
  const f = { file, releases, requests: [], announced: [], errors: 0, time: 100 * DAY, status: 200, preferences: createPreferences(file) };
  f.preferences.set(settings);
  f.create = () => createUpdates({ current, platform, arch, preferences: f.preferences, now: () => f.time,
    fetch: async (url, options) => {
      f.requests.push({ url, options });
      return { ok: f.status === 200, text: async () => typeof f.releases === 'string' ? f.releases : JSON.stringify(f.releases) };
    },
    onAvailable: (found, isNew) => f.announced.push([found.tag, isNew]), onError: () => { f.errors++; } });
  f.updates = f.create();
  return f;
}

test('tags separate the Desktop and Core versions', () => {
  for (const [label, desktop, core] of [['0.6.0-dev-2.19.0', '0.6.0-dev', '2.19.0'], ['0.5.1-2.13.0-dev', '0.5.1', '2.13.0-dev'],
    ['0.5.7-dev.1-2.17.1', '0.5.7-dev.1', '2.17.1'], ['0.5.4-dev-2.15.0-dev', '0.5.4-dev', '2.15.0-dev'], ['0.4.3', '0.4.3', null]]) {
    assert.deepEqual(parseTag(`desktop-v${label}`), { tag: `desktop-v${label}`, desktop, core });
  }
  for (const tag of ['v2.19.0', 'desktop-v1', 'desktop-v1.2.3/../x', 'desktop-v1.2.3?x=1', 'desktop-v01.2.3', '', null, {}, `desktop-v1.2.3-${'a'.repeat(200)}`]) {
    assert.equal(parseTag(tag), null, String(tag));
  }
});

test('versions follow SemVer precedence', () => {
  const ordered = ['0.5.9', '0.6.0-dev', '0.6.0-dev.1', '0.6.0-dev.2', '0.6.0-dev.10', '0.6.0-rc.1', '0.6.0', '0.10.0'];
  for (let i = 0; i < ordered.length; i++) for (let j = 0; j < ordered.length; j++) {
    assert.equal(Math.sign(compareVersions(ordered[i], ordered[j])), Math.sign(i - j), `${ordered[i]} ${ordered[j]}`);
  }
});

test('only published releases with an installer for this platform count', () => {
  const releases = [release('0.6.1-2.20.0'), release('0.9.0-3.0.0', { draft: true }), release('0.8.0-3.0.0', { assets: [] }),
    { tag_name: 'v9.0.0', draft: false, assets: [] }, null, release('0.6.0-2.19.0')];
  assert.equal(newestRelease(releases, SETUP).desktop, '0.6.1');
  assert.equal(newestRelease(releases, 'mac-arm64.dmg'), null);
  assert.equal(newestRelease([release('0.6.0-dev-2.19.0'), release('0.6.0-dev-2.19.1')], SETUP).core, '2.19.1');
  assert.throws(() => newestRelease({ message: 'rate limit' }, SETUP));
});

test('a manual check sends no identifying data and reports newer, current and failed results', async () => {
  const f = fixture({ releases: [release('0.6.1-2.20.0')] });
  assert.equal(f.requests.length, 0);
  const [found, repeated] = await Promise.all([f.updates.check(), f.updates.check()]);
  assert.equal(found, repeated);
  assert.equal(f.requests.length, 1);
  assert.equal(f.requests[0].url, RELEASES_URL);
  assert.equal(f.requests[0].options.credentials, 'omit');
  assert.deepEqual(Object.keys(f.requests[0].options.headers), ['Accept']);
  assert.equal(releasePage(found), 'https://github.com/askac/standterm/releases/tag/desktop-v0.6.1-2.20.0');
  assert.equal(f.create().available.tag, found.tag, 'A known update is still shown after a restart');
  for (const label of ['0.6.0-dev-2.19.0', '0.5.9-2.18.0']) {
    const same = fixture({ releases: [release(label)] });
    assert.equal(await same.updates.check(), null);
    assert.equal(same.updates.available, null);
  }
  // A newer Core alone is an update; a trial build newer than the release is not outdated.
  assert.equal((await fixture({ releases: [release('0.6.0-dev-2.19.1')] }).updates.check()).core, '2.19.1');
  assert.equal(await fixture({ releases: [release('0.6.0-dev-2.19.0')], current: { desktop: '0.6.0-dev.2', core: '2.19.0' } }).updates.check(), null);
  for (const releases of ['<html>', '{}', [], [release('0.6.1-2.20.0', { assets: [] })]]) {
    await assert.rejects(fixture({ releases }).updates.check());
  }
  const denied = fixture(); denied.status = 403;
  await assert.rejects(denied.updates.check());
  await assert.rejects(fixture({ releases: [release('0.6.1-2.20.0')], platform: 'linux' }).updates.check());
});

test('daily checks are opt-in, announce a version once and stay quiet when offline', async () => {
  const f = fixture({ releases: [release('0.6.1-2.20.0')] });
  await f.updates.checkWhenDue();
  assert.equal(f.requests.length, 0);
  f.preferences.set({ checkUpdates: true });
  await f.updates.checkWhenDue();
  assert.deepEqual(f.announced, [['desktop-v0.6.1-2.20.0', true]]);
  f.time += DAY - 1; await f.updates.checkWhenDue();
  assert.equal(f.requests.length, 1);
  f.time += 1; await f.updates.checkWhenDue();
  assert.deepEqual(f.announced.at(-1), ['desktop-v0.6.1-2.20.0', false]);
  f.releases = [release('0.6.2-2.21.0')]; f.time += DAY; await f.updates.checkWhenDue();
  assert.deepEqual(f.announced.at(-1), ['desktop-v0.6.2-2.21.0', true]);
  // A failure is retried at the next hourly tick, and a clock set back does not stop checks.
  f.releases = 'offline'; f.time += DAY; await f.updates.checkWhenDue();
  assert.equal(f.errors, 1);
  f.releases = []; await f.updates.checkWhenDue();
  assert.equal(f.errors, 2);
  f.releases = [release('0.6.2-2.21.0')]; f.time -= 50 * DAY; await f.updates.checkWhenDue();
  assert.equal(f.errors, 2);
  assert.equal(f.requests.length, 6);
});

test('Desktop preferences keep valid values and ignore damaged files', () => {
  const f = fixture({ settings: { developerItems: true } });
  assert.equal(createPreferences(f.file).get('developerItems'), true);
  fs.writeFileSync(f.file, JSON.stringify({ version: 1, developerItems: 'yes', checkUpdates: true, latestTag: 5 }));
  const mixed = createPreferences(f.file);
  assert.deepEqual(['developerItems', 'checkUpdates', 'latestTag'].map(mixed.get), [false, true, '']);
  for (const text of ['{', 'null', '{"version":2,"developerItems":true}']) {
    fs.writeFileSync(f.file, text);
    assert.equal(createPreferences(f.file).get('developerItems'), false);
  }
  assert.deepEqual(fs.readdirSync(path.dirname(f.file)), ['desktop-settings.json']);
  const blocked = createPreferences(path.join(f.file, 'child.json'));
  assert.equal(blocked.set({ developerItems: true }), false);
  assert.equal(blocked.get('developerItems'), true);
});

test('Help shows engineering items only when enabled', () => {
  for (const locale of ['en', 'zh-TW']) {
    const { t } = create(locale), calls = [];
    const actions = Object.fromEntries(['checkForUpdates', 'openRelease', 'setAutomatic', 'setDeveloper', 'openLogs', 'showAbout']
      .map(name => [name, value => calls.push([name, value])]));
    const ids = menu => menu.submenu.map(item => item.id).filter(Boolean);
    const basic = helpMenu({ ...actions, t });
    assert.equal(basic.label, t('desktop.toolbar.menu_help'));
    assert.deepEqual(ids(basic), ['update-check', 'update-automatic', 'diagnostics-logs', 'developer-items', 'desktop-about']);
    const full = helpMenu({ ...actions, t, developer: true, coreSource: () => {}, developerItems: [{ id: 'diagnostics-status' }],
      update: { desktop: '0.6.1' }, logWritable: false });
    assert.deepEqual(ids(full), ['update-available', 'update-check', 'update-automatic', 'diagnostics-logs', 'developer-items',
      'core-source', 'diagnostics-status', 'desktop-about']);
    assert.equal(full.submenu[0].label, t('desktop.update.menu_available', { version: '0.6.1' }));
    assert.ok(full.submenu.some(item => item.label === t('desktop.diagnostics.log_unwritable')));
    basic.submenu.find(item => item.id === 'developer-items').click({ checked: true });
    basic.submenu.find(item => item.id === 'update-automatic').click({ checked: false });
    assert.deepEqual(calls, [['setDeveloper', true], ['setAutomatic', false]]);
  }
});
