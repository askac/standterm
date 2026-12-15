'use strict';

const fs = require('node:fs');
const path = require('node:path');

const BUNDLE_HELPERS = ['bootstrap.py', 'windows_job.py', 'runtime.py', 'runtime_cleanup.py',
  'runtime_upgrade.py', 'core_manager.py', 'backend.py'];

// electron-builder interprets filters as globs. Only emit literal relative paths.
function bundleFiles(manifest) {
  const core = Object.keys(manifest.files).sort().map(file => {
    for (const part of file.split('/')) {
      if (!/^[A-Za-z0-9_.+-]+$/.test(part) || part === '.' || part === '..'
          || /^(?:__pycache__|.*\.py[co])$/i.test(part)) {
        throw new Error('Invalid Core bundle path: ' + file);
      }
    }
    return 'core/' + file;
  });
  return ['manifest.json', ...BUNDLE_HELPERS, ...core];
}

// Check the entire copied tree, including empty directories and non-regular entries.
function verifyBundle(directory, expected) {
  const missing = new Set(expected);
  const directories = new Set();
  for (const file of expected) {
    for (let parent = path.posix.dirname(file); parent !== '.'; parent = path.posix.dirname(parent)) {
      directories.add(parent);
    }
  }
  function visit(root, prefix) {
    for (const entry of fs.readdirSync(root, { withFileTypes: true })) {
      const name = prefix + entry.name;
      if (entry.isDirectory() && directories.has(name)) visit(path.join(root, entry.name), name + '/');
      else if (!entry.isFile() || !missing.delete(name)) throw new Error('Unexpected bundle entry: ' + name);
    }
  }
  if (!fs.lstatSync(directory).isDirectory()) throw new Error('Expected a bundle directory.');
  visit(directory, '');
  if (missing.size) throw new Error('Missing bundle files: ' + [...missing].join(', '));
}

module.exports = { BUNDLE_HELPERS, bundleFiles, verifyBundle };
