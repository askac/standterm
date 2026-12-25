'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { randomUUID } = require('node:crypto');

// Desktop-only choices for one backend mode. Core never reads this file.
const DEFAULTS = Object.freeze({ developerItems: false, webBrowser: false, checkUpdates: false, lastUpdateCheck: 0, latestTag: '' });

function createPreferences(file) {
  let values = { ...DEFAULTS };
  try {
    if (fs.statSync(file).size <= 16384) {
      const data = JSON.parse(fs.readFileSync(file, 'utf8'));
      if (data?.version === 1) {
        for (const key of Object.keys(DEFAULTS)) {
          if (typeof data[key] === typeof DEFAULTS[key]) values[key] = data[key];
        }
      }
    }
  } catch { /* Missing or invalid preferences use the defaults. */ }
  return {
    get: key => values[key],
    // A choice stays active for this run even when it cannot be saved.
    set(changes) {
      values = { ...values, ...changes };
      const temporary = `${file}.${randomUUID()}.tmp`;
      try {
        fs.mkdirSync(path.dirname(file), { recursive: true });
        fs.writeFileSync(temporary, JSON.stringify({ version: 1, ...values }, null, 2), { flag: 'wx', mode: 0o600 });
        fs.renameSync(temporary, file);
        return true;
      } catch {
        return false;
      } finally {
        try { fs.unlinkSync(temporary); } catch { /* The rename already moved it. */ }
      }
    },
  };
}

module.exports = { createPreferences };
