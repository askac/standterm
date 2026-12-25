'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createQuitGuard, createHiddenNotice } = require('../session-lifetime.cjs');

test('quit asks only while Core reports open terminals', async () => {
  const asked = [];
  let answer = false;
  let report = { terminals: 2 };
  const guard = createQuitGuard({ status: async () => report, confirm: async count => { asked.push(count); return answer; } });
  assert.equal(await guard(), false);
  answer = true;
  assert.equal(await guard(), true);
  assert.deepEqual(asked, [2, 2]);
  for (report of [{ terminals: 0 }, {}, { terminals: '2' }]) assert.equal(await guard(), true);
  assert.equal(asked.length, 2);
});

test('an unreachable Core does not block quitting', async () => {
  const guard = createQuitGuard({ status: async () => { throw new Error('offline'); },
    confirm: async () => { throw new Error('must not ask'); } });
  assert.equal(await guard(), true);
});

test('the hidden-window notice appears once per run and only on Windows', () => {
  const shown = [];
  const tray = { displayBalloon: options => shown.push(options) };
  const t = key => key;
  const notice = createHiddenNotice({ tray, platform: 'win32', t });
  notice();
  notice();
  assert.deepEqual(shown, [{ iconType: 'info', title: 'desktop.tray.hidden_title', content: 'desktop.tray.hidden_message' }]);
  createHiddenNotice({ tray, platform: 'darwin', t })();
  assert.equal(shown.length, 1);
  assert.doesNotThrow(createHiddenNotice({ tray: { displayBalloon: () => { throw new Error('unavailable'); } }, platform: 'win32', t }));
});
