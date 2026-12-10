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

// Enforce canonical opl.package.v2 ui.mcp_apps contract (forbid deprecated draft ui.surfaces)
if (oplPkg?.ui?.surfaces !== undefined) {
  drifts.push('opl-package.json: deprecated ui.surfaces must be migrated to ui.mcp_apps');
}
const mcpServerIds = new Set((oplPkg?.provides?.mcp_servers ?? []).map(s => s?.id).filter(Boolean));
const mcpApps = oplPkg?.ui?.mcp_apps;
if (!Array.isArray(mcpApps) || mcpApps.length === 0) {
  drifts.push('opl-package.json: ui.mcp_apps must declare at least one MCP App entry');
} else {
  for (const app of mcpApps) {
    if (!app?.id || !app?.title?.['zh-CN'] || !app?.title?.['en-US']) {
      drifts.push(`opl-package.json: ui.mcp_apps entry ${JSON.stringify(app?.id)} missing id or bilingual title`);
    }
    if (!mcpServerIds.has(app?.mcp_server_id)) {
      drifts.push(`opl-package.json: ui.mcp_apps[${app?.id}] references unknown mcp_server_id=${JSON.stringify(app?.mcp_server_id)}`);
    }
    if (typeof app?.resource_uri !== 'string' || !/^ui:\/\/[a-z0-9][a-z0-9._-]*\/.+$/.test(app.resource_uri)) {
      drifts.push(`opl-package.json: ui.mcp_apps[${app?.id}] has invalid resource_uri=${JSON.stringify(app?.resource_uri)}`);
    }
  }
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
