import { App, applyDocumentTheme, applyHostStyleVariables } from '@modelcontextprotocol/ext-apps';

const $ = id => document.getElementById(id);
const app = new App({ name: 'OPL Image Lab', version: '0.2.0' }, { availableDisplayModes: ['inline', 'fullscreen'] });
const labels = { submitting: '正在提交', queued: '排队中', running: '正在生成', completed: '生成完成', failed: '生成失败', cancelled: '已取消', cancel_requested: '正在取消', unknown: '结果待核对' };
const active = new Set(['submitting', 'queued', 'running', 'cancel_requested', 'unknown']);
const DEFAULT_PROFILES = {
  qwen21_turbo: { id: 'qwen21_turbo', display_name: 'Qwen-Image 2.1 Turbo', license: 'Qwen-Research', default_width: 1024, default_height: 1024, default_steps: 8, default_cfg: 1.0, max_refs: 4, supports_transparent: true },
  qwen2512_apache: { id: 'qwen2512_apache', display_name: 'Qwen-Image 2512 + Edit-2511 (Apache-2.0)', license: 'Apache-2.0', default_width: 1024, default_height: 1024, default_steps: 8, default_cfg: 1.0, max_refs: 3, supports_transparent: false },
};
const state = {
  ready: false,
  remote: false,
  profiles: { ...DEFAULT_PROFILES },
  defaultProfile: 'qwen21_turbo',
  refs: [],
  task: null,
  view: 'result',
  loupe: false,
  curtainPct: 50,
  busy: false,
  selection: 0,
  original: null,
  output: null,
  advancedUrl: null,
};
let polling = false;

function currentProfile() {
  const id = $('profile').value || state.defaultProfile;
  return state.profiles[id] || state.profiles[state.defaultProfile] || DEFAULT_PROFILES.qwen21_turbo;
}

function syncProfileControls({ applyDefaults = false } = {}) {
  const prof = currentProfile();
  $('transparent').disabled = state.busy || !prof.supports_transparent;
  $('transparent-row').classList.toggle('disabled', !prof.supports_transparent);
  if (!prof.supports_transparent) $('transparent').checked = false;
  if (applyDefaults) {
    $('steps').value = prof.default_steps;
    $('cfg').value = prof.default_cfg;
  }
  const maxRefs = prof.max_refs || 4;
  $('input-label').textContent = state.refs.length
    ? `已添加 ${state.refs.length}/${maxRefs} 张参考图（点击继续添加）`
    : `点击、拖入或粘贴参考图（最多 ${maxRefs} 张）`;
  const modeTag = state.remote ? '远端节点推理' : '本机推理';
  $('model-info').textContent = `${prof.display_name} · ${prof.license} · ${modeTag}`;
}

function renderRefs() {
  const list = $('ref-list');
  list.replaceChildren();
  list.hidden = state.refs.length === 0;
  state.refs.forEach((asset, index) => {
    const item = document.createElement('div');
    item.className = 'ref-item';
    const img = document.createElement('img');
    img.src = asset.data_uri || '';
    img.alt = `参考图 ${index + 1}`;
    const badge = document.createElement('span');
    badge.className = 'ref-badge';
    badge.textContent = `<image${index + 1}>`;
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'ref-remove';
    remove.title = '移除';
    remove.textContent = '×';
    remove.onclick = event => {
      event.preventDefault();
      event.stopPropagation();
      state.refs.splice(index, 1);
      state.original = state.refs[0] || null;
      if (!state.refs.length && !state.output) state.view = 'result';
      render();
      context();
    };
    item.append(img, badge, remove);
    list.append(item);
  });
}

function theme(context = {}) {
  applyDocumentTheme(context.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'));
  document.body.toggleAttribute('data-ds-dark-theme', document.documentElement.dataset.theme === 'dark');
  if (context.styles?.variables) applyHostStyleVariables(context.styles.variables);
}
app.onhostcontextchanged = theme;
function notice(message) { $('notice').textContent = message; $('notice').hidden = false; }
async function call(name, args = {}) {
  const response = await app.callServerTool({ name, arguments: args });
  if (response.isError) throw Error(response.structuredContent?.error || response.content?.find(c => c.type === 'text')?.text || '操作未完成。');
  return { ...response.structuredContent, ...response._meta };
}
async function run(fn) {
  if (state.busy) return;
  state.busy = true; $('notice').hidden = true; render();
  try { await fn(); } catch (error) { notice(error.message); }
  finally { state.busy = false; render(); }
}
function bind(id, fn) { $(id).onclick = event => { event.preventDefault(); run(fn); }; }
function render() {
  const hasRefs = state.refs.length > 0;
  $('generate').disabled = state.busy || !state.ready;
  $('generate').textContent = hasRefs ? `按描述编辑（${state.refs.length} 张参考图）` : '生成图片';
  $('prompt-label').textContent = hasRefs ? '想怎样融合或修改参考图？' : '想生成什么画面？';
  $('prompt').placeholder = hasRefs
    ? '例如：将 <image2> 中的人物放入 <image1> 的背景，保持光影自然。'
    : '例如：一只立体剪纸风格的小绵羊医生图标，柔和光影，背景干净。';
  $('cancel').disabled = state.busy || !state.task || !active.has(state.task.status) || !state.ready;
  $('reuse').disabled = state.busy || !state.output;
  $('download').disabled = state.busy || !state.output;
  $('clear-input').disabled = state.busy || !hasRefs;
  $('start').disabled = state.busy || state.ready || state.remote;
  $('start').hidden = state.ready || state.remote;
  $('release').disabled = state.busy || !state.ready;
  $('stop').disabled = state.busy || !state.ready || state.remote;
  $('stop').hidden = state.remote;
  syncProfileControls();
  renderRefs();
  const canCompare = Boolean(state.original && state.output);
  if (state.view === 'curtain' && !canCompare) state.view = state.output ? 'result' : 'original';
  const isCurtain = state.view === 'curtain' && canCompare;
  const originalVisible = !isCurtain && Boolean(state.original && (state.view !== 'result' || !state.output));
  $('original-figure').hidden = !originalVisible;
  $('result-figure').hidden = isCurtain || !state.output || state.view === 'original';
  $('curtain-stage').hidden = !isCurtain;
  if (state.original) {
    $('original').src = state.original.data_uri;
    $('curtain-before').src = state.original.data_uri;
  }
  if (state.output) {
    $('result').src = state.output.data_uri;
    $('curtain-after').src = state.output.data_uri;
  }
  $('curtain-after').style.clipPath = `inset(0 0 0 ${state.curtainPct}%)`;
  $('curtain-divider').style.left = `${state.curtainPct}%`;
  $('curtain-slider').value = String(state.curtainPct);
  $('curtain-pct').textContent = `${Math.round(state.curtainPct)}%`;
  const hasAnyImage = Boolean(state.original || state.output);
  if (!hasAnyImage) state.loupe = false;
  $('preview').classList.toggle('is-loupe', Boolean(state.loupe && !isCurtain));
  $('toggle-loupe').disabled = !hasAnyImage || isCurtain;
  $('toggle-loupe').setAttribute('aria-pressed', String(Boolean(state.loupe && !isCurtain)));
  $('empty-preview').hidden = hasAnyImage;
  for (const view of ['result', 'original', 'compare', 'curtain']) $('show-' + view).setAttribute('aria-pressed', String(view === state.view));
  $('show-original').disabled = !state.original;
  $('show-compare').disabled = !canCompare;
  $('show-curtain').disabled = !canCompare;
  const task = state.task;
  const idleCopy = state.remote ? '已连接远端推理节点，原图与生成结果保存在本机工作区。' : '图片与指令在本机处理。';
  $('task-status').textContent = task
    ? `${labels[task.status] || task.status}${task.backend_offline ? ' · 后台离线，记录已保留' : ''}${task.message ? ' · ' + task.message : ''}${task.output ? ` · ${task.output.width} × ${task.output.height}` : ''}`
    : idleCopy;
}
async function context() {
  try {
    await app.updateModelContext({
      structuredContent: {
        navigation: { task_id: state.task?.task_id, image_ref: state.refs[0]?.asset_ref },
        selection: {
          task_id: state.task?.task_id,
          status: state.task?.status,
          profile: $('profile').value,
          input_ref: state.refs[0]?.asset_ref,
          input_refs: state.refs.map(r => r.asset_ref),
          output_ref: state.task?.output?.asset_ref,
        },
      },
    });
  } catch { /* Reopening still reads the domain owner. */ }
}
async function status() {
  const data = await call('image_status');
  state.ready = data.service.ready;
  state.remote = Boolean(data.remote);
  state.advancedUrl = data.advanced_url;
  if (data.profiles && typeof data.profiles === 'object') {
    state.profiles = data.profiles;
    state.defaultProfile = data.default_profile || Object.keys(data.profiles)[0] || 'qwen21_turbo';
    const sel = $('profile');
    const prev = sel.value;
    if (sel.options.length !== Object.keys(data.profiles).length) {
      sel.replaceChildren();
      for (const [id, meta] of Object.entries(data.profiles)) {
        const opt = document.createElement('option');
        opt.value = id;
        opt.textContent = `${meta.display_name}（${meta.license}）`;
        sel.append(opt);
      }
      sel.value = data.profiles[prev] ? prev : state.defaultProfile;
    }
  }
  $('service').textContent = state.ready
    ? (data.service.running || data.service.pending ? `运行 ${data.service.running} · 排队 ${data.service.pending}` : (state.remote ? '远端节点已就绪' : '本机服务已就绪'))
    : (state.remote ? '远端节点未就绪' : '本机服务未启动');
  render();
}
async function image(reference) { return call('image_read_asset', { asset_ref: reference }); }
async function addRef(asset, { replace = false } = {}) {
  const epoch = ++state.selection;
  const maxRefs = currentProfile().max_refs || 4;
  if (!replace && state.refs.length >= maxRefs) {
    throw Error(`当前模型最多支持 ${maxRefs} 张参考图，请先移除部分图片。`);
  }
  const preview = asset.data_uri ? asset : await image(asset.asset_ref);
  if (epoch !== state.selection) return;
  if (replace) {
    state.refs = [preview];
  } else if (!state.refs.some(r => r.asset_ref === preview.asset_ref)) {
    state.refs.push(preview);
  }
  state.original = state.refs[0] || null;
  state.output = null;
  state.task = null;
  state.view = 'original';
  if (state.refs.length === 1) {
    const ratio = preview.width / preview.height;
    const longEdge = 1024;
    $('width').value = ratio >= 1 ? longEdge : Math.max(256, Math.round(longEdge * ratio / 16) * 16);
    $('height').value = ratio >= 1 ? Math.max(256, Math.round(longEdge / ratio / 16) * 16) : longEdge;
  }
  render();
  await context();
}
async function importFile(file, { replace = false } = {}) {
  if (!file || file.size > 25 * 1024 * 1024) throw Error('请选择不超过 25 MB 的图片。');
  const encoded = await new Promise((accept, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(Error('图片读取失败。'));
    reader.onload = () => accept(reader.result.split(',')[1]);
    reader.readAsDataURL(file);
  });
  await addRef(await call('image_import', { base64: encoded }), { replace });
}
async function importUrl(url) {
  if (!/^https?:\/\//i.test(url)) throw Error('请输入公开图片的 HTTP 或 HTTPS 直链。');
  await addRef(await call('image_import', { url }));
  $('url-row').hidden = true;
}
async function selectTask(task) {
  const epoch = ++state.selection;
  const data = await call('image_get_task', { task_id: task.task_id });
  if (epoch !== state.selection) return;
  state.task = data;
  state.refs = [];
  state.original = null;
  state.output = null;
  state.view = 'result';
  if (data.request.profile && state.profiles[data.request.profile]) {
    $('profile').value = data.request.profile;
  }
  for (const key of ['prompt', 'width', 'height', 'steps', 'cfg', 'seed']) {
    if (data.request[key] !== undefined && data.request[key] !== null) $(key).value = data.request[key];
  }
  $('shift').value = data.request.shift ?? '';
  $('transparent').checked = Boolean(data.request.transparent);
  const refs = Array.isArray(data.request.image_refs) && data.request.image_refs.length
    ? data.request.image_refs
    : (data.request.image_ref ? [data.request.image_ref] : []);
  const [loadedRefs, output] = await Promise.all([
    Promise.all(refs.map(ref => image(ref))),
    data.output ? image(data.output.asset_ref) : null,
  ]);
  if (epoch !== state.selection) return;
  state.refs = loadedRefs;
  state.original = loadedRefs[0] || null;
  state.output = output;
  render();
  await context();
}
async function history() {
  const data = await call('image_list_tasks');
  $('history-list').replaceChildren();
  for (const task of data.tasks) {
    const button = document.createElement('button'); button.type = 'button'; button.className = 'history-item';
    const title = document.createElement('span'); title.textContent = task.request.prompt;
    const description = document.createElement('span'); description.textContent = labels[task.status] || task.status;
    button.append(title, description); button.setAttribute('aria-current', String(task.task_id === state.task?.task_id));
    button.onclick = () => run(() => selectTask(task)); $('history-list').append(button);
  }
  if (!data.tasks.length) $('history-list').textContent = '还没有生成任务。';
}

let stopConfirmTimer = null;
function clearStopConfirm() {
  if (stopConfirmTimer) { clearTimeout(stopConfirmTimer); stopConfirmTimer = null; }
  delete $('stop').dataset.confirm;
  $('stop').textContent = '停止推理服务';
}
$('profile').onchange = () => {
  syncProfileControls({ applyDefaults: true });
  const maxRefs = currentProfile().max_refs || 4;
  if (state.refs.length > maxRefs) {
    state.refs = state.refs.slice(0, maxRefs);
    notice(`已自动保留前 ${maxRefs} 张参考图以匹配当前模型上限。`);
  }
  render();
  context();
};
bind('start', async () => { await call('image_control', { action: 'start' }); $('service').textContent = '推理服务正在启动…'; });
bind('release', async () => { const result = await call('image_control', { action: 'release' }); notice(result.message || '模型未加载。'); await status(); });
bind('stop', async () => {
  if ($('stop').dataset.confirm !== 'true') {
    $('stop').dataset.confirm = 'true';
    $('stop').textContent = '确认停止所有页面';
    if (stopConfirmTimer) clearTimeout(stopConfirmTimer);
    stopConfirmTimer = setTimeout(clearStopConfirm, 8000);
    return;
  }
  try {
    await call('image_control', { action: 'stop' });
    state.ready = false;
    $('service').textContent = '推理服务正在停止…';
  } finally {
    clearStopConfirm();
  }
});
bind('advanced', () => state.advancedUrl && app.openLink({ url: state.advancedUrl }));
bind('cancel', async () => { const ident = state.task.task_id; const task = await call('image_cancel_task', { task_id: ident }); if (state.task?.task_id === ident) state.task = task; await context(); });
bind('reuse', async () => { await addRef(state.output, { replace: true }); $('prompt').value = ''; $('prompt').focus(); });
bind('download', async () => {
  const data = await call('image_read_asset', { asset_ref: state.output.asset_ref, download: true });
  const bytes = Uint8Array.from(atob(data.data_uri.split(',')[1]), c => c.charCodeAt(0));
  const url = URL.createObjectURL(new Blob([bytes], { type: 'image/png' }));
  const anchor = document.createElement('a'); anchor.href = url; anchor.download = 'qwen-' + state.task.task_id + '.png'; anchor.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
});
bind('history-toggle', async () => { $('history').hidden = !$('history').hidden; if (!$('history').hidden) await history(); });
bind('refresh-history', history);
bind('url-toggle', () => { $('url-row').hidden = !$('url-row').hidden; if (!$('url-row').hidden) $('image-url').focus(); });
bind('import-url', () => importUrl($('image-url').value.trim()));
bind('clear-input', async () => { ++state.selection; state.refs = []; state.task = null; state.original = null; state.output = null; state.view = 'result'; state.loupe = false; await context(); });
for (const view of ['result', 'original', 'compare', 'curtain']) bind('show-' + view, () => { state.view = view; });
bind('toggle-loupe', () => { state.loupe = !state.loupe; });
$('curtain-slider').oninput = event => { state.curtainPct = Number(event.target.value); render(); };
(() => {
  const vp = $('curtain-viewport');
  let dragging = false;
  const updateFromEvent = ev => {
    const rect = vp.getBoundingClientRect();
    if (!rect.width) return;
    state.curtainPct = Math.max(0, Math.min(100, ((ev.clientX - rect.left) / rect.width) * 100));
    render();
  };
  vp.addEventListener('pointerdown', ev => { dragging = true; vp.setPointerCapture?.(ev.pointerId); updateFromEvent(ev); });
  vp.addEventListener('pointermove', ev => { if (dragging) updateFromEvent(ev); });
  vp.addEventListener('pointerup', () => { dragging = false; });
  vp.addEventListener('pointercancel', () => { dragging = false; });
})();
$('pick-preview').onclick = () => $('file').click();
$('file').onchange = event => {
  const files = [...event.target.files];
  event.target.value = '';
  run(async () => { for (const f of files) await importFile(f); });
};
$('dropzone').onkeydown = event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); $('file').click(); } };
$('dropzone').ondragover = event => { event.preventDefault(); $('dropzone').classList.add('dragging'); };
$('dropzone').ondragleave = () => $('dropzone').classList.remove('dragging');
$('dropzone').ondrop = event => {
  event.preventDefault(); $('dropzone').classList.remove('dragging');
  const transfer = event.dataTransfer;
  const files = [...transfer.files].filter(f => f.type.startsWith('image/'));
  if (files.length) {
    run(async () => { for (const f of files) await importFile(f); });
    return;
  }
  const html = transfer.getData('text/html');
  const source = html ? new DOMParser().parseFromString(html, 'text/html').querySelector('img')?.src : null;
  const url = source || transfer.getData('text/uri-list').split('\n').find(line => /^https?:\/\//i.test(line.trim())) || transfer.getData('text/plain').trim();
  run(() => importUrl(url));
};
document.addEventListener('paste', event => {
  const file = [...(event.clipboardData?.items || [])].find(item => item.type.startsWith('image/'))?.getAsFile();
  if (file) { event.preventDefault(); run(() => importFile(file)); }
});
$('generate-form').onsubmit = event => event.preventDefault();
$('generate').onclick = event => {
  event.preventDefault();
  if (!$('generate-form').reportValidity()) return;
  run(async () => {
    const ident = crypto.randomUUID();
    const request = {
      task_id: ident,
      profile: $('profile').value,
      prompt: $('prompt').value,
      transparent: Boolean($('transparent').checked && currentProfile().supports_transparent),
    };
    if (state.refs.length === 1) {
      request.image_ref = state.refs[0].asset_ref;
      request.image_refs = [state.refs[0].asset_ref];
    } else if (state.refs.length > 1) {
      request.image_refs = state.refs.map(r => r.asset_ref);
    }
    for (const key of ['width', 'height', 'steps', 'cfg', 'seed']) request[key] = Number($(key).value);
    if ($('shift').value !== '') request.shift = Number($('shift').value);
    const epoch = ++state.selection;
    state.task = { task_id: ident, status: 'submitting' }; state.original = state.refs[0] || null; state.output = null; state.view = 'result'; render();
    try { const task = await call('image_generate', request); if (epoch === state.selection) state.task = task; }
    catch (error) { if (epoch === state.selection) state.task = { task_id: ident, status: 'unknown', message: error.message }; throw error; }
    await context(); if (!$('history').hidden) await history();
  });
};
app.ontoolresult = result => {
  const focus = result.structuredContent?.focus;
  if (focus?.task_id) run(() => selectTask({ task_id: focus.task_id }));
  else if (focus?.image_ref) run(async () => addRef(await image(focus.image_ref), { replace: true }));
};
await app.connect(); theme(app.getHostContext()); await status();
setInterval(async () => {
  if (polling || state.busy) return;
  polling = true;
  try {
    await status();
    if (state.task && active.has(state.task.status)) {
      const ident = state.task.task_id, epoch = state.selection;
      const task = await call('image_get_task', { task_id: ident });
      if (epoch === state.selection && state.task?.task_id === ident) {
        const changed = state.task.status !== task.status; state.task = task;
        if (task.output && !state.output) { const output = await image(task.output.asset_ref); if (epoch === state.selection) state.output = output; }
        if (changed) { await context(); if (!$('history').hidden) await history(); }
      }
    }
    render();
  } catch (error) { $('service').textContent = '连接中断，任务记录仍保留'; }
  finally { polling = false; }
}, 2500);
