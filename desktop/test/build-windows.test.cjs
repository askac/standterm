'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { checkPaths, checkDirectory } = require('../build-windows.cjs');

test('reject Python cache directories and loose bytecode in archive paths', () => {
  for (const name of ['__pycache__', 'bundle/__pycache__/runtime.cpython-313.pyc',
    '/lib/__pycache__/other.txt', 'bundle\\core\\tools\\__PYCACHE__\\data',
    'module.pyc', 'resources\\tools\\module.PYO']) {
    assert.throws(() => checkPaths([name]), /Python cache/);
  }
  checkPaths(['runtime.py', 'lib/pycache.md', 'docs/module.pyc.txt']);
});

test('check the whole extracted tree including empty caches outside Core', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'standterm-build-test-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const bundle = path.join(root, 'resources', 'bundle');
  fs.mkdirSync(path.join(bundle, 'core'), { recursive: true });
  fs.writeFileSync(path.join(bundle, 'runtime.py'), '');
  checkDirectory(root);
  fs.mkdirSync(path.join(bundle, '__pycache__'));
  assert.throws(() => checkDirectory(root), /__pycache__/);
});
