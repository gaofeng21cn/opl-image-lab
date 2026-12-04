import { build } from 'esbuild';
import { readFile, writeFile, mkdir, copyFile, readdir } from 'node:fs/promises';
import { dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
process.chdir(dirname(fileURLToPath(import.meta.url)));
const out = 'dist';
await mkdir(out, { recursive: true });
const ui = await build({ entryPoints: ['app.js'], bundle: true, format: 'esm', platform: 'browser', write: false, minify: true, legalComments: 'inline' });
const template = await readFile('index.html', 'utf8');
const style = await readFile('dsh-theme.css', 'utf8') + '\n' + await readFile('style.css', 'utf8');
await writeFile(out + '/index.html', template.replace('/* STYLE */', () => style).replace('/* SCRIPT */', () => ui.outputFiles[0].text.replace(/<\/script/gi, '<\\/script')));
await copyFile('DSH-LICENSE.txt', out + '/DSH-LICENSE.txt');
await build({ entryPoints: ['server.mjs'], outfile: out + '/server.mjs', bundle: true, platform: 'node', format: 'esm', target: 'node22', legalComments: 'inline', banner: { js: 'import { createRequire as _createRequire } from "node:module"; const require = _createRequire(import.meta.url);' } });
let notices = 'OPL Image Lab third-party notices\n\n';
const lock = JSON.parse(await readFile('package-lock.json', 'utf8'));
for (const [path, entry] of Object.entries(lock.packages)) {
  if (!path || entry.dev) continue;
  const pkg = JSON.parse(await readFile(path + '/package.json', 'utf8'));
  notices += `${pkg.name} ${pkg.version} (${pkg.license || entry.license || 'See upstream'})\n`;
  for (const file of (await readdir(path)).filter(name => /^(licen[sc]e|copying|notice)(\.|$)/i.test(name)).sort()) {
    try { notices += await readFile(path + '/' + file, 'utf8') + '\n'; } catch {}
  }
  notices += '\n';
}
await writeFile(out + '/THIRD_PARTY_NOTICES.txt', notices.replace(/\r\n/g, '\n').replace(/[ \t]+$/gm, '').trimEnd() + '\n');
