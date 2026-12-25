'use strict';

const { allowedNavigation } = require('./policy.cjs');

function loopbackHost(hostname) {
  const host = hostname.toLowerCase().replace(/\.$/, '');
  return host === 'localhost' || host.endsWith('.localhost') || /^127\./.test(host) || host === '[::1]'
    || host.startsWith('[::ffff:') || host === '0.0.0.0' || host === '[::]';
}

function externalUrl(raw, origin) {
  if (typeof raw !== 'string' || raw.length > 4096 || /[\s\u0000-\u001f\u007f\u202a-\u202e\u2066-\u2069\\]/.test(raw)) return null;
  try {
    const url = new URL(raw);
    if (!['http:', 'https:'].includes(url.protocol) || !url.hostname || url.username || url.password
        || url.origin === origin || loopbackHost(url.hostname)) return null;
    return url.href;
  } catch { return null; }
}

// confirm() resolves to true for the default browser, 'internal' for the StandTerm window.
function createExternalOpener({ origin, owner, confirm, open, notify, reject = () => {} }) {
  let pending = false;
  return async (raw, source) => {
    const url = externalUrl(raw, origin);
    const valid = () => !owner.isDestroyed() && !source.isDestroyed()
      && allowedNavigation(owner.getURL(), origin);
    if (pending || !valid()) return false;
    if (!url) { reject(); return false; }
    pending = true;
    try {
      const choice = await confirm(url);
      if (![true, 'internal'].includes(choice) || !valid()) return false;
      await open(url, choice);
      return true;
    } catch {
      try { await notify(); } catch { /* The owner may close while the OS dialog is pending. */ }
      return false;
    } finally { pending = false; }
  };
}

module.exports = { externalUrl, loopbackHost, createExternalOpener };
