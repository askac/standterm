'use strict';

// Keep local builds in a fresh stage until the installer itself passes inspection.
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { artifactNames, stagedReleaseIdentity } = require('./release-identity.cjs');

function checkPaths(names) {
  for (const name of names) {
    if (/(?:^|[\\/])__pycache__(?:[\\/]|$)|\.py[co]$/i.test(name)) {
      throw new Error('Python cache in Desktop package: ' + name);
    }
  }
}

function checkDirectory(directory) {
  checkPaths(fs.readdirSync(directory, { recursive: true }));
}

function inspectInstaller(stage, installer, sevenZip) {
  const inspection = fs.mkdtempSync(path.join(stage, 'inspect-'));
  const extract = (file, ...entries) => execFileSync(sevenZip,
    ['x', '-aos', file, ...entries], { cwd: inspection, stdio: 'inherit' });
  extract(installer, '$PLUGINSDIR/app-64.7z');
  extract(path.join(inspection, '$PLUGINSDIR', 'app-64.7z'));
  checkDirectory(inspection);
  const resources = path.join(inspection, 'resources');
  const asar = path.join(stage, 'node_modules', '@electron', 'asar');
  checkPaths(require(asar).listPackage(path.join(resources, 'app.asar')));
  execFileSync(process.execPath, [path.join(__dirname, 'test', 'package-inspect.cjs'),
    resources, stage, asar], { stdio: 'inherit' });
}

async function buildWindows() {
  const args = process.argv.slice(2);
  if (args.length < 1 || args.length > 2 || args.some(arg => !arg || arg.startsWith('-'))) {
    throw new Error('Usage: node desktop/build-windows.cjs <Core tag> [Core source revision]');
  }
  if (process.platform !== 'win32' || process.arch !== 'x64') throw new Error('Use Windows x64 Node.js.');
  const [tag, source = tag] = args;
  const installed = path.join(process.env.ProgramFiles, '7-Zip', '7z.exe');
  const sevenZip = fs.existsSync(installed) ? installed : '7z.exe';
  execFileSync(sevenZip, ['i'], { stdio: 'ignore' });
  const stage = execFileSync(process.execPath, [path.join(__dirname, 'stage-windows.cjs'),
    '--core-ref', source], { encoding: 'utf8' }).trim();
  console.log('Windows build stage:', stage);
  execFileSync(process.execPath, [path.join(__dirname, 'test', 'core-release-inspect.cjs'),
    stage, tag, source], { stdio: 'inherit' });
  execFileSync('cmd.exe', ['/d', '/c', 'npm.cmd ci --no-audit --no-fund'], { cwd: stage, stdio: 'inherit' });
  checkDirectory(path.join(stage, 'bundle'));

  const builder = require(path.join(stage, 'node_modules', 'electron-builder'));
  const { afterAllArtifactBuild } = require(path.join(stage, 'electron-builder.cjs'));
  const { installer } = artifactNames(stagedReleaseIdentity(stage), 'win32', 'x64');
  // Defer the usual release copy until we can inspect the final NSIS payload.
  const artifactPaths = await builder.build({
    projectDir: stage, targets: builder.Platform.WINDOWS.createTarget('nsis', builder.Arch.x64),
    config: { afterAllArtifactBuild: null }, publish: 'never',
  });
  const setup = artifactPaths.find(file => path.basename(file) === installer);
  if (!setup) throw new Error('Missing Windows installer: ' + installer);
  inspectInstaller(stage, setup, sevenZip);
  await afterAllArtifactBuild({ artifactPaths });
  console.log('Verified installer:', path.join(__dirname, 'dist', 'release', path.basename(stage), installer));
}

if (require.main === module) buildWindows().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

module.exports = { checkPaths, checkDirectory };
