const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const telnet = require('../static/js/standterm-telnet-profiles.js');

const PROFILES = 'standterm.telnetProfiles.v1';
const storage = values => ({ values: { ...values }, getItem(key) { return this.values[key] ?? null; },
    setItem(key, value) { this.values[key] = value; } });
const target = (host, extra) => telnet.normalizeTarget({ host, port: '23', ...extra });

test('option values match the backend', () => {
    const source = fs.readFileSync(path.join(__dirname, '../terminal_backends/telnet.py'), 'utf8');
    const block = source.match(/TELNET_OPTIONS = \{\n([\s\S]*?)\n\}/)[1];
    const backend = Object.fromEntries([...block.matchAll(/'(\w+)': \(([^)]*)\)/g)]
        .map(([, name, values]) => [name, [...values.matchAll(/'([^']+)'/g)].map(match => match[1])]));
    assert.deepEqual(Object.fromEntries(Object.values(telnet.OPTIONS).map(({ field, values }) => [field, values])), backend);
});

test('profiles from earlier versions gain default options', () => {
    const old = { name: 'Switch', host: 'switch.test', port: '2323', encoding: 'big5', networkOrigin: 'windows' };
    const [profile] = telnet.loadProfiles(storage({ [PROFILES]: JSON.stringify([old]) }));
    assert.deepEqual(profile, { ...old, terminalType: 'xterm-256color', enterKey: 'auto', backspace: 'del',
        localEcho: 'off', negotiation: 'active', keepalive: '0',
        agentNotes: '', agentModeLimit: 'direct_active' });
});

test('saving a connection keeps the Agent settings of its profile', () => {
    const settings = { agentNotes: 'Read only switch', agentModeLimit: 'observe' };
    const profiles = [{ name: 'Switch', ...target('a.test'), ...settings }];
    const saved = telnet.saveConnection(profiles, target('a.test', { backspace: 'bs' }));
    assert.deepEqual([saved.backspace, saved.agentNotes, saved.agentModeLimit], ['bs', 'Read only switch', 'observe']);
    assert.equal(telnet.normalizeProfile({ ...saved, agentModeLimit: 'unknown' }).agentModeLimit, 'observe');
});

test('unreadable profiles are reported instead of becoming an empty list', () => {
    const good = { name: 'A', host: 'a.test', port: '23', encoding: 'utf-8', networkOrigin: 'core' };
    for (const value of ['{', '{}', JSON.stringify([good, good]), JSON.stringify([{ ...good, port: '0' }]),
        JSON.stringify([{ ...good, keepalive: '7' }])]) {
        assert.throws(() => telnet.loadProfiles(storage({ [PROFILES]: value })), undefined, value);
    }
    assert.deepEqual(telnet.loadHistory(storage({ 'standterm.telnetHistory.v1': '{' })), []);
});

test('history keeps the newest settings for each endpoint', () => {
    const store = storage();
    telnet.saveHistory(store, [target('A.test', { enterKey: 'lf' }), target('a.test'), target('a.test', { networkOrigin: 'windows' }),
        ...Array.from({ length: 9 }, (_, i) => target(`h${i}.test`))]);
    const history = telnet.loadHistory(store);
    assert.equal(history.length, telnet.HISTORY_LIMIT);
    assert.deepEqual(history.slice(0, 3).map(item => [item.host, item.networkOrigin, item.enterKey]),
        [['A.test', 'core', 'lf'], ['a.test', 'windows', 'auto'], ['h0.test', 'core', 'auto']]);
});

test('saving a connection updates its profile only when the match is clear', () => {
    const profiles = [];
    assert.equal(telnet.saveConnection(profiles, target('a.test')).name, 'a.test:23');
    assert.equal(telnet.saveConnection(profiles, target('a.test', { backspace: 'bs' })).name, 'a.test:23');
    assert.deepEqual(profiles.map(profile => profile.backspace), ['bs']);
    profiles.push({ name: 'Second', ...target('a.test') });
    assert.equal(telnet.saveConnection(profiles, target('a.test'), 'Second').name, 'Second');
    assert.equal(telnet.saveConnection(profiles, target('a.test')).name, 'a.test:23 (2)');
    // A selected profile whose endpoint was edited stays as it was.
    assert.equal(telnet.saveConnection(profiles, target('b.test'), 'Second').name, 'b.test:23');
    assert.equal(profiles.find(profile => profile.name === 'Second').host, 'a.test');
});

test('imports add renamed copies and skip identical or invalid profiles', () => {
    const local = [telnet.normalizeProfile({ name: 'Switch', ...target('a.test') })];
    const imported = telnet.normalizeImport({ profiles: [local[0], { name: 'Switch', host: 'b.test', port: 23 },
        { name: 'Bad', host: 'has space', port: '23' }, null], history: 'invalid' });
    assert.deepEqual(imported.history, []);
    assert.deepEqual(telnet.mergeProfiles(local, imported.profiles).map(({ name, host }) => [name, host]),
        [['Switch', 'a.test'], ['Switch (2)', 'b.test']]);
    assert.deepEqual(telnet.normalizeImport(undefined), { profiles: [], history: [] });
    assert.ok(telnet.uniqueName('x'.repeat(64), [{ name: 'x'.repeat(64) }]).length <= 64);
});

test('form fields round trip', () => {
    const value = target('a.test', { networkOrigin: 'windows', enterKey: 'cr', keepalive: '60', encoding: 'big5' });
    const form = { host: value.host, port: value.port, encoding: value.encoding, network_origin: 'windows', ...telnet.toFormFields(value) };
    assert.deepEqual(telnet.fromFormFields(form), value);
});
