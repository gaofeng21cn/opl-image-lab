#!/usr/bin/env node
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const checkOnly = process.argv.includes('--check');
const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const semverRe = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;

const oplPkgPath = resolve(root, 'opl-package.json');
const oplPkg = JSON.parse(readFileSync(oplPkgPath, 'utf8'));
const version = String(oplPkg?.identity?.version ?? '').trim();

const drifts = [];
if (!semverRe.test(version)) {
  console.error(`[version-drift] opl-package.json: invalid identity.version=${JSON.stringify(version)}`);
  process.exit(1);
}

function syncJsonVersion(relPath, updater) {
  const fullPath = resolve(root, relPath);
  if (!existsSync(fullPath)) return;
  const orig = readFileSync(fullPath, 'utf8');
  const data = JSON.parse(orig);
  const mismatched = updater(data);
  if (mismatched) {
    if (checkOnly) {
      drifts.push(`${relPath}: version drifted from ${version}`);
    } else {
      writeFileSync(fullPath, JSON.stringify(data, null, 2) + '\n', 'utf8');
    }
  }
}

syncJsonVersion('plugin.json', data => {
  if (data.version !== version) {
    data.version = version;
    return true;
  }
  return false;
});

syncJsonVersion('miniapp/package.json', data => {
  if (data.version !== version) {
    data.version = version;
    return true;
  }
  return false;
});

syncJsonVersion('miniapp/package-lock.json', data => {
  let changed = false;
  if (data.version !== version) {
    data.version = version;
    changed = true;
  }
  if (data.packages && data.packages[''] && data.packages[''].version !== version) {
    data.packages[''].version = version;
    changed = true;
  }
  return changed;
});

function syncRegexVersion(relPath, regex, label) {
  const fullPath = resolve(root, relPath);
  const orig = readFileSync(fullPath, 'utf8');
  let matched = false;
  const updated = orig.replace(regex, (_, prefix, current, suffix) => {
    matched = true;
    return `${prefix}${version}${suffix}`;
  });
  if (!matched) {
    drifts.push(`${relPath}: missing ${label}`);
  } else if (updated !== orig) {
    if (checkOnly) {
      drifts.push(`${relPath}: ${label} drifted from ${version}`);
    } else {
      writeFileSync(fullPath, updated, 'utf8');
    }
  }
}

syncRegexVersion(
  'miniapp/server.mjs',
  /(new\s+McpServer\(\{\s*name:\s*'[^']+',\s*version:\s*')([^']+)(')/,
  'McpServer version'
);
syncRegexVersion(
  'miniapp/app.js',
  /(new\s+App\(\{\s*name:\s*'[^']+',\s*version:\s*')([^']+)(')/,
  'App version'
);

if (drifts.length > 0) {
  for (const item of drifts) console.error(`[version-drift] ${item}`);
  process.exit(1);
}
