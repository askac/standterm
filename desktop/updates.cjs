'use strict';

const RELEASES_URL = 'https://api.github.com/repos/askac/standterm/releases?per_page=50';
const RELEASE_PAGE = 'https://github.com/askac/standterm/releases/tag/';
const CHECK_INTERVAL_MS = 24 * 60 * 60 * 1000;
const RETRY_INTERVAL_MS = 60 * 60 * 1000;
const REQUEST_TIMEOUT_MS = 15000;
const MAX_RESPONSE_CHARS = 4 * 1024 * 1024;
const NUMBER = '(?:0|[1-9][0-9]*)\\.(?:0|[1-9][0-9]*)\\.(?:0|[1-9][0-9]*)';
// A tag pairs both versions, such as desktop-v0.6.0-dev-2.19.0. Older tags name only Desktop.
const TAG = new RegExp(`^desktop-v(${NUMBER}(?:-[0-9A-Za-z.-]+?)??)(?:-(${NUMBER}(?:-[A-Za-z][0-9A-Za-z.]*)?))?$`);

function parseTag(tag) {
  const match = typeof tag === 'string' && tag.length <= 100 ? TAG.exec(tag) : null;
  return match && { tag, desktop: match[1], core: match[2] || null };
}

// SemVer precedence: a prerelease precedes its release, and numbers precede words.
function compareVersions(left, right) {
  const parse = value => {
    const [, numbers, prerelease] = /^([0-9.]+)(?:-([^+]*))?/.exec(value);
    return { numbers: numbers.split('.').map(Number), prerelease: prerelease ? prerelease.split('.') : [] };
  };
  const a = parse(left), b = parse(right);
  for (let i = 0; i < 3; i++) if (a.numbers[i] !== b.numbers[i]) return a.numbers[i] - b.numbers[i];
  if (!a.prerelease.length || !b.prerelease.length) return b.prerelease.length - a.prerelease.length;
  for (let i = 0; i < Math.max(a.prerelease.length, b.prerelease.length); i++) {
    const x = a.prerelease[i], y = b.prerelease[i];
    if (x === undefined) return -1;
    if (y === undefined) return 1;
    if (x === y) continue;
    const xNumber = /^\d+$/.test(x), yNumber = /^\d+$/.test(y);
    if (xNumber && yNumber) return Number(x) - Number(y);
    if (xNumber !== yNumber) return xNumber ? -1 : 1;
    return x < y ? -1 : 1;
  }
  return 0;
}

function compareReleases(left, right) {
  return compareVersions(left.desktop, right.desktop)
    || (left.core && right.core ? compareVersions(left.core, right.core) : 0);
}

// Every Desktop release is currently marked as a prerelease, so that flag is not a filter.
function newestRelease(releases, suffix) {
  if (!Array.isArray(releases)) throw new Error('Invalid release list.');
  let newest = null;
  for (const release of releases) {
    const parsed = release?.draft === false ? parseTag(release.tag_name) : null;
    if (!parsed) continue;
    const installer = `StandTerm-Desktop-${parsed.tag.slice('desktop-v'.length)}-${suffix}`;
    if (!Array.isArray(release.assets) || !release.assets.some(asset => asset?.name === installer)) continue;
    if (!newest || compareReleases(parsed, newest) > 0) newest = parsed;
  }
  return newest;
}

function createUpdates({ current, platform, arch, fetch, preferences, onAvailable, onError = () => {}, now = Date.now }) {
  const suffix = { 'win32-x64': 'win32-x64-Setup.exe', 'darwin-arm64': 'mac-arm64.dmg' }[`${platform}-${arch}`];
  const newerOnly = release => release && compareReleases(release, current) > 0 ? release : null;
  let pending = null;
  let timer = null;
  let available = newerOnly(parseTag(preferences.get('latestTag')));

  async function request() {
    // Send no version, identifier or cookie; GitHub sees an ordinary public request.
    const response = await fetch(RELEASES_URL, { headers: { Accept: 'application/vnd.github+json' },
      credentials: 'omit', redirect: 'error', signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) });
    if (!response.ok) throw new Error('Release request failed.');
    const text = await response.text();
    if (text.length > MAX_RESPONSE_CHARS) throw new Error('Release response is too large.');
    const newest = newestRelease(JSON.parse(text), suffix);
    // An empty result means the list was unusable, not that this version is current.
    if (!newest) throw new Error('No release for this platform.');
    available = newerOnly(newest);
    preferences.set({ lastUpdateCheck: now(), latestTag: newest.tag });
    return available;
  }
  function check() {
    if (!pending) pending = request().finally(() => { pending = null; });
    return pending;
  }
  async function checkWhenDue() {
    if (!preferences.get('checkUpdates') || Math.abs(now() - preferences.get('lastUpdateCheck')) < CHECK_INTERVAL_MS) return;
    const known = preferences.get('latestTag');
    try {
      const release = await check();
      // Announce each version once; the menu keeps showing it afterwards.
      if (release) onAvailable(release, release.tag !== known);
    } catch { onError(); }
  }
  return {
    check, checkWhenDue,
    get available() { return available; },
    start() {
      if (timer) return;
      void checkWhenDue();
      timer = setInterval(() => { void checkWhenDue(); }, RETRY_INTERVAL_MS);
    },
    stop() { clearInterval(timer); timer = null; },
  };
}

const releasePage = release => RELEASE_PAGE + encodeURIComponent(release.tag);

module.exports = { parseTag, compareVersions, compareReleases, newestRelease, createUpdates, releasePage, RELEASES_URL };
