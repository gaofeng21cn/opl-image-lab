import test from 'node:test';
import assert from 'node:assert/strict';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { mkdtemp, rm, realpath, cp, readFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';

const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const PAYLOAD_ENTRIES = [
  'opl-package.json',
  'mcp.json',
  'plugin.json',
  'model-profile.json',
  'skills',
  'scripts',
  'custom_nodes',
  'workflows',
  'miniapp/dist',
];

test('installed payload exposes standard UI and the same local owner to a no-UI client', async () => {
  const marketplace = JSON.parse(await readFile(resolve(repoRoot, '.agents/plugins/marketplace.json'), 'utf8'));
  assert.equal(marketplace.plugins[0].source.path, '.');
  const mcp = JSON.parse(await readFile(resolve(repoRoot, 'mcp.json'), 'utf8'));
  const entryArg = mcp.mcpServers['opl-image'].args[0];
  assert.equal(entryArg, '${PLUGIN_ROOT}/miniapp/dist/server.mjs');
  const manifest = JSON.parse(await readFile(resolve(repoRoot, 'opl-package.json'), 'utf8'));
  assert.equal(manifest.schema_version, 'opl.package.v2');
  assert.equal(manifest.identity.id, 'opl-image');
  assert.equal(manifest.content_lock, undefined);
  assert.equal(manifest.ui.surfaces, undefined);
  assert.equal(manifest.ui.mcp_apps[0].id, 'opl-image.workbench');
  assert.equal(manifest.ui.mcp_apps[0].resource_uri, 'ui://opl-image/workbench.html');

  const client = new Client({ name: 'image-contract-test', version: '1' }, { capabilities: {} });
  const temporary = await mkdtemp(resolve(tmpdir(), 'opl-image-test-'));
  const workspace = resolve(temporary, 'personal data');
  const payload = resolve(temporary, 'installed plugin');
  for (const rel of PAYLOAD_ENTRIES) {
    await cp(resolve(repoRoot, rel), resolve(payload, rel), { recursive: true });
  }
  const serverEntry = resolve(payload, entryArg.replace('${PLUGIN_ROOT}/', ''));
  await client.connect(new StdioClientTransport({ command: 'node', args: [serverEntry], cwd: temporary, env: { ...process.env, OPL_IMAGE_WORKSPACE: workspace, OPL_IMAGE_PYTHON: process.env.OPL_IMAGE_PYTHON || 'python3' } }));
  try {
    const { tools } = await client.listTools();
    assert.equal(tools.find(t => t.name === 'open_image_workbench')._meta.ui.resourceUri, 'ui://opl-image/workbench.html');
    assert.equal(tools.find(t => t.name === 'open_image_workbench').annotations.readOnlyHint, true);
    assert.deepEqual(tools.find(t => t.name === 'image_read_asset')._meta.ui.visibility, ['app']);
    const resource = await client.readResource({ uri: 'ui://opl-image/workbench.html' });
    assert.equal(resource.contents[0].mimeType, 'text/html;profile=mcp-app');
    assert.ok(resource.contents[0].text.includes('data-opl-family="opl-apps"'));
    const result = await client.callTool({ name: 'open_image_workbench', arguments: {} });
    assert.ok(!result.isError); assert.equal(typeof result.structuredContent.service.ready, 'boolean');
    assert.equal(result.structuredContent.default_profile, 'qwen21_turbo');
    assert.ok(result.structuredContent.profiles.qwen21_turbo);
    assert.ok(result.structuredContent.profiles.qwen2512_apache);
    assert.equal(result.structuredContent.workspace, await realpath(workspace));
    const invalid = await client.callTool({ name: 'image_get_task', arguments: { task_id: crypto.randomUUID() } });
    assert.equal(invalid.isError, true);
  } finally { await client.close(); await rm(temporary, { recursive: true, force: true }); }
});
