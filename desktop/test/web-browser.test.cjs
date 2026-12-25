'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { allowedWebRequest, pointsToThisComputer, browserUserAgent, windowTitle } = require('../web-browser.cjs');
const { createExternalOpener } = require('../external-links.cjs');

test('web pages reach the network but not this computer', () => {
  for (const url of ['https://example.com/a', 'http://192.168.1.1/', 'wss://example.com/socket',
    'data:image/png;base64,AA==', 'blob:https://example.com/id', `https://example.com/${'x'.repeat(9000)}`]) {
    assert.equal(allowedWebRequest(url), true, url.slice(0, 60));
  }
  for (const url of ['http://127.0.0.1:54321/', 'ws://127.0.0.1:54321/socket.io/', 'http://localhost:3000',
    'https://app.localhost', 'http://[::1]/', 'http://[::ffff:127.0.0.1]/', 'http://2130706433/', 'http://0.0.0.0/',
    'file:///C:/Windows/win.ini', 'devtools://devtools/x', 'chrome://gpu', 'ftp://example.com/', 'nonsense']) {
    assert.equal(allowedWebRequest(url), false, url);
  }
});

test('a public name that points at this computer is recognized', async () => {
  const resolver = (...addresses) => async () => ({ endpoints: addresses.map(address => ({ address })) });
  for (const address of ['127.0.0.1', '127.8.8.8', '::1', '::ffff:7f00:1', '0.0.0.0', '::']) {
    assert.equal(await pointsToThisComputer('http://name.example/', resolver('203.0.113.5', address)), true, address);
  }
  assert.equal(await pointsToThisComputer('http://name.example/', resolver('203.0.113.5', '192.168.1.1', '2001:db8::1')), false);
  assert.equal(await pointsToThisComputer('http://name.example/', async () => { throw new Error('ERR_NAME_NOT_RESOLVED'); }), false);
  assert.equal(await pointsToThisComputer('data:text/plain,x', async () => assert.fail('must not resolve')), false);
});

test('the browser identity omits application names and versions', () => {
  assert.equal(browserUserAgent('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
    + 'StandTerm Desktop/0.6.0 Chrome/140.0.0.0 Electron/44.2.0 Safari/537.36'),
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36');
});

test('the window title starts with the address', () => {
  assert.equal(windowTitle('https://example.com/a?b', 'https://bank.example\n - Login'), 'https://example.com - https://bank.example - Login');
  assert.equal(windowTitle('http://192.168.1.1:8080/', ''), 'http://192.168.1.1:8080');
  assert.ok(windowTitle('https://example.com', 'x'.repeat(999)).length < 200);
  assert.equal(windowTitle('', ''), '');
});

test('the link confirmation selects one destination and rejects unknown answers', async () => {
  const origin = 'http://127.0.0.1:54321';
  const contents = { isDestroyed: () => false, getURL: () => origin };
  const opened = [];
  for (const [answer, expected] of [['internal', true], [true, true], [false, false], [undefined, false], ['other', false]]) {
    const open = createExternalOpener({ origin, owner: contents, confirm: async () => answer,
      open: async (url, choice) => opened.push([url, choice]), notify: async () => {} });
    assert.equal(await open('https://example.com', contents), expected);
  }
  assert.deepEqual(opened, [['https://example.com/', 'internal'], ['https://example.com/', true]]);
});
