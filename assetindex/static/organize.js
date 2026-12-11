'use strict';

// Organize page: run the analysis, review proposals (accept, reject, edit, split, keep).
// Names and paths come from the asset storage and the model: always set text, never HTML.

const PAGE_SIZE = 50;
const POLL_BUSY_MS = 3000;
const POLL_IDLE_MS = 15000;
const HEADERS = { 'X-Requested-With': 'fetch', 'Content-Type': 'application/json' };
const TABS = [
  ['proposed', '待确认'], ['duplicates', '重复'], ['accepted', '已确认'],
  ['rejected', '已拒绝'], ['todo', '未分析'], ['failed', '失败'], ['all', '全部'],
];
const STATUS_LABELS = { todo: '未分析', proposed: '待确认', accepted: '已确认', rejected: '已拒绝' };
const PHASES = { units: '整理包列表', sampling: '抽样比对文件', hashing: '细比可能重复的文件', classifying: '让模型看图归类' };
const EMPTY = {
  proposed: '没有要确认的建议。新放进来的包分析完会出现在这里。',
  duplicates: '没有发现重复的包。',
  failed: '没有分析失败的包。',
  todo: '没有还没分析的包。',
};
const view = { root: '', show: 'proposed', category: '', q: '', offset: 0, seq: 0, statusSeq: 0, timer: 0, wasBusy: false };

// $ and el come from common.js.

function size(bytes) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let n = bytes;
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return `${n.toFixed(i ? 1 : 0)} ${units[i]}`;
}

async function api(url, options = {}) {
  const resp = await fetch(url, options);
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try { detail = (await resp.json()).detail ?? detail; } catch { /* not JSON */ }
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  return resp.json();
}

const post = (url, body) => api(url, { method: 'POST', headers: HEADERS, body: JSON.stringify(body) });

function card(label, value, note) {
  return el('div', { className: 'org-card' }, [
    el('div', { className: 'org-card-value', text: value }),
    el('div', { className: 'org-card-label', text: label }),
    ...(note ? [el('div', { className: 'org-card-note', text: note })] : []),
  ]);
}

function renderSummary(data) {
  const counts = data.counts[view.root] ?? {};
  const report = data.report[view.root];
  renderSteps(counts);
  const cards = [card('个包', String(counts.all ?? 0), report ? '' : '还没分析过')];
  if (report) {
    cards.push(card('组重复的包', String(report.dup_groups), `多出 ${report.dup_copies} 份，可省 ${size(report.dup_wasted)}`));
    cards.push(card('处跨包重复文件', String(report.files.groups), `可省 ${size(report.files.wasted)}，只提示，不建议移动`));
    cards.push(card('处包内重复文件', String(report.files.inner_groups), `${size(report.files.inner_wasted)}，多数是正常的（如 fbx 自带贴图）`));
    const damaged = report.files.damaged ?? [];
    if (damaged.length) cards.push(card('组疑似损坏的副本', String(damaged.length), '大小和抽样相同、内容不同，见下方列表'));
  }
  $('o-summary').replaceChildren(...cards);
  renderDamaged(report?.files.damaged ?? []);
  $('o-tabs').replaceChildren(...TABS.map(([key, label]) => {
    const button = el('button', { type: 'button', className: key === view.show ? 'tab active' : 'tab', text: `${label} ${counts[key] ?? 0}` });
    button.addEventListener('click', () => { view.show = key; renderSummary(data); reload(); });
    return button;
  }));
}

// What is left to do at each of the three steps, in words.
function renderSteps(counts) {
  const todo = counts.todo ?? 0;
  const failed = counts.failed ?? 0;
  $('o-step1').textContent = (todo ? `还有 ${todo} 个包没分析。` : '所有包都分析过了。')
    + (failed ? `${failed} 个分析失败，在列表「失败」里重试。` : '');
  const dups = counts.duplicates ?? 0;
  const pending = (counts.proposed ?? 0) + dups;
  $('o-step2').textContent = pending
    ? `有 ${pending} 条等你确认${dups ? `（其中 ${dups} 条是重复的包，建议移到 _Duplicates）` : ''}。`
    : '现在没有要你确认的建议。';
  $('o-step3').textContent = `已确认并移动 ${counts.accepted ?? 0} 个包。`;
}

function renderDamaged(groups) {
  const box = $('o-damaged');
  box.hidden = !groups.length;
  if (!groups.length) return;
  box.replaceChildren(
    el('summary', { text: `${groups.length} 组疑似损坏的副本：大小和抽样都一样，整个读出来却不同` }),
    el('p', { className: 'org-damaged-hint', text: '可能是拷贝时某一份坏了几个字节，也可能是不同版本。不算重复，不会被移动。用 7z t 文件名（或 unrar t）测试，报错的那份是坏的。' }),
    el('ul', {}, groups.map((g) => el('li', {}, [
      el('span', { className: 'org-damaged-size', text: size(g.size) }),
      ...g.paths.map((p) => el('code', { text: p })),
    ]))),
  );
}

function jobText(job) {
  const where = job.root ? `${job.root}:/${job.prefix ?? ''}` : '';
  if (job.running) {
    const phase = PHASES[job.phase] ?? '';
    const count = job.total ? `${job.done + job.failed}/${job.total}` : '';
    return `正在分析 ${where}：${phase} ${count}${job.failed ? `，失败 ${job.failed}` : ''}${job.current ? `，当前 ${job.current}` : ''}`;
  }
  if (job.requested) return '已提交，等后台开始（如果正在做看图描述或打标签，会等它做完）…';
  if (!job.finished) return '';
  const when = new Date(job.finished * 1000).toLocaleString('zh-CN', { hour12: false });
  const summary = `上次分析（${when}，${where}）：归类 ${job.done}/${job.total}${job.failed ? `，失败 ${job.failed}` : ''}`;
  if (job.error) return `${summary}。${job.error}`;
  return job.stopped ? `${summary}，已手动停止。` : `${summary}。`;
}

function renderJob(data) {
  const job = data.job;
  const busy = job.running || job.requested;
  $('o-status').textContent = data.model_ready ? jobText(job) : '要先在「设置 › 看图模型」里设置好看图模型。';
  $('o-start').hidden = busy;
  $('o-start').disabled = !data.model_ready;
  $('o-stop').hidden = !busy;
  const untagged = data.untagged?.[$('o-form').root.value] ?? 0;
  $('o-tag').textContent = untagged ? `补打标签（${untagged} 个）` : '补打标签';
  $('o-tag').disabled = !data.model_ready || !untagged;
  const bar = $('o-bar');
  bar.hidden = !job.running || !job.total;
  bar.max = Math.max(1, job.total);
  bar.value = job.done + job.failed;
  if (view.wasBusy && !busy) reload();  // finished: new proposals
  view.wasBusy = busy;
  return busy;
}

async function refresh() {
  clearTimeout(view.timer);
  const seq = ++view.statusSeq;
  let busy = view.wasBusy;
  try {
    const data = await api('/api/organize');
    if (seq !== view.statusSeq) return;  // a newer refresh is on its way (and will reschedule)
    if (!view.root) initRoots(data);
    renderSummary(data);
    busy = renderJob(data);
  } catch (err) {
    if (seq !== view.statusSeq) return;
    $('o-status').textContent = `状态读取失败：${err.message}`;
  }
  clearTimeout(view.timer);  // a call that overlapped this one must not leave a second chain
  view.timer = setTimeout(refresh, busy ? POLL_BUSY_MS : POLL_IDLE_MS);
}

function initRoots(data) {
  const select = $('o-form').root;
  select.replaceChildren(...data.roots.map((r) => el('option', { value: r }, [r])));
  $('o-root-label').hidden = data.roots.length < 2;  // one root: nothing to choose
  view.root = data.roots[0] ?? '';
  $('o-cats').replaceChildren(...data.categories.map((c) => el('li', {}, [el('code', { text: c.path }), ` ${c.description}`])));
  $('o-category').append(...data.categories.map((c) => el('option', { value: c.path, text: c.path })),
    ...data.targets.map((t) => el('option', { value: t, text: t })));
  select.addEventListener('change', () => { view.root = select.value; refresh(); reload(); });
  reload();
}

function actionButton(label, handler, strong = false) {
  const button = el('button', { type: 'button', className: strong ? 'link-btn strong' : 'link-btn', text: label });
  button.addEventListener('click', async () => {
    button.disabled = true;
    try { await handler(); } catch (err) { alert(err.message); } finally { button.disabled = false; }
  });
  return button;
}

function targetEditor(item, holder) {
  const input = el('input', { type: 'text', className: 'org-target-input', value: item.target ?? '' });
  const save = actionButton('保存', async () => {
    await post('/api/organize/units/target', { root: view.root, path: item.path, target: input.value });
    afterChange();
  }, true);
  const cancel = actionButton('取消', async () => holder.replaceChildren(...targetView(item, holder)));
  holder.replaceChildren(input, save, cancel);
  input.focus();
}

function targetView(item, holder) {
  if (!item.target) return [el('span', { className: 'muted', text: item.error ? `失败：${item.error}` : '还没分析' })];
  return [
    el('span', { className: 'org-target', text: item.target }),
    actionButton('改', async () => targetEditor(item, holder)),
  ];
}

function row(item) {
  const name = item.path.split('/').pop();
  const dir = item.path.slice(0, item.path.length - name.length);
  const check = el('input', { type: 'checkbox', className: 'org-check', 'aria-label': `选中 ${item.path}` });
  check.dataset.path = item.path;
  let thumb = el('div', { className: 'org-thumb empty', text: item.is_dir ? '📁' : '📄' });
  if (item.thumb) {
    thumb = el('button', { type: 'button', className: 'org-thumb-btn', title: '看大图', 'aria-label': `看大图：${item.path}` },
      [el('img', { src: item.thumb, alt: '', loading: 'lazy', className: 'org-thumb' })]);
    thumb.addEventListener('click', () => openPictures(item));
  }
  const target = el('div', { className: 'org-target-line' });
  target.replaceChildren(...targetView(item, target));
  const actions = [];
  if (item.target && item.status !== 'accepted') actions.push(actionButton('确认', () => decide([item.path], 'accept'), true));
  if (item.target && item.status !== 'rejected') actions.push(actionButton('拒绝', () => decide([item.path], 'reject')));
  if (item.status === 'accepted' || item.status === 'rejected') actions.push(actionButton('撤回', () => decide([item.path], 'reset')));
  if ((item.target || item.error) && item.status !== 'accepted' && !item.dup_of) actions.push(actionButton('重新分析', () => decide([item.path], 'redo')));
  const setAside = item.path.startsWith('_待删除/') || (item.status === 'accepted' && item.category === '_待删除');
  if (!setAside) actions.push(actionButton('标为待删除', async () => {
    if (!window.confirm(`把「${item.path}」标为待删除？确定后马上移到 _待删除/，之后在「加密包 / 待删除」里统一删除。`)) return;
    await post('/api/organize/units/target', { root: view.root, path: item.path, target: `_待删除/${name}` });
    afterChange();
  }));
  if (item.dup_of) actions.push(actionButton('改为保留这份', async () => { await post('/api/organize/units/keep', { root: view.root, path: item.path }); afterChange(); }));
  if (item.is_dir) actions.push(actionButton('拆开', async () => { await post('/api/organize/split', { root: view.root, path: item.path }); afterChange(); }));
  const parent = dir.replace(/\/$/, '');
  if (parent) {  // the server refuses top-level category folders (UE, Unity...)
    actions.push(actionButton('合并', async () => {
      if (!window.confirm(`把「${parent}」整个当成一个包？里面分开的包会合在一起，它们的建议作废。`)) return;
      await post('/api/organize/join', { root: view.root, path: parent });
      afterChange();
    }));
  }
  return el('li', { className: `org-row status-${item.status}` }, [
    check,
    thumb,
    el('div', { className: 'org-main' }, [
      el('div', { className: 'org-from' }, [
        el('span', { className: 'muted', text: dir }), el('strong', { text: name }),
        el('span', { className: 'muted', text: ` · ${item.is_dir ? `${item.files} 个文件 · ` : ''}${size(item.size)}` }),
      ]),
      el('div', { className: 'org-to' }, [el('span', { className: 'arrow', text: '→' }), target]),
      ...(item.reason ? [el('div', { className: 'org-reason', text: item.reason })] : []),
    ]),
    el('div', { className: 'org-side' }, [
      el('span', { className: `org-badge ${item.dup_of ? 'dup' : item.status}`, text: item.dup_of ? '重复' : STATUS_LABELS[item.status] }),
      el('div', { className: 'org-actions' }, actions),
    ]),
  ]);
}

async function load(reset) {
  if (!view.root) return;
  if (reset) view.offset = 0;
  const seq = ++view.seq;
  if (reset) { view.total = null; showAcceptAll(); }  // no stale count while the new list loads
  const params = new URLSearchParams({ root: view.root, show: view.show, category: view.category, q: view.q, limit: PAGE_SIZE, offset: view.offset });
  try {
    const data = await api(`/api/organize/units?${params}`);
    if (seq !== view.seq) return;
    const rows = data.items.map(row);
    if (reset) $('o-list').replaceChildren(...rows); else $('o-list').append(...rows);
    view.offset += data.items.length;
    $('o-count').textContent = data.total ? `${data.total} 个` : (EMPTY[view.show] ?? '这里没有包。');
    view.total = data.total;
    showAcceptAll();
    $('o-more').hidden = view.offset >= data.total;
    $('o-all').checked = false;
  } catch (err) {
    if (seq === view.seq) $('o-count').textContent = `读取失败：${err.message}`;
  }
}

const reload = () => load(true);

function afterChange() {
  refresh();
  reload();
  refreshMoves();  // a confirmed pack starts moving right away
}

const DECIDE_BATCH = 500;  // the server takes at most this many paths per request

async function decide(paths, action) {
  if (!paths.length) return;
  for (let i = 0; i < paths.length; i += DECIDE_BATCH) {
    await post('/api/organize/units/decide', { root: view.root, paths: paths.slice(i, i + DECIDE_BATCH), action });
  }
  afterChange();
}

// "确认这个分类全部": only for one category's suggestions or duplicates, never the whole list.
function showAcceptAll() {
  const button = $('o-accept-all');
  button.hidden = !view.category || view.category === '_Unsorted' || !['proposed', 'duplicates'].includes(view.show) || !view.total;
  button.textContent = `确认这个分类全部（${view.total ?? 0} 个）`;
}

async function acceptAll() {
  const what = view.q ? `「${view.category}」里路径或目标含「${view.q}」的` : `「${view.category}」里`;
  if (!confirm(`确认${what}全部 ${view.total} 个包？确认后马上移动到建议的位置，之后可以在移动记录里撤销。`)) return;
  const r = await post('/api/organize/units/accept-all', { root: view.root, show: view.show, category: view.category, q: view.q });
  $('o-count').textContent = `已确认 ${r.changed} 个`;
  afterChange();
}

// ---- large view ----

let picturesSeq = 0;

function showPicture(picture, button) {
  const img = el('img', { src: picture.large, alt: picture.name });
  img.addEventListener('error', () => {  // a .uasset or .eps without a picture inside, an undecodable file
    $('ov-main').replaceChildren(el('span', { className: 'muted', text: '无法预览这个文件' }));
  });
  $('ov-main').replaceChildren(img);
  $('ov-name').textContent = picture.name;
  $('ov-open').href = picture.large;
  document.querySelectorAll('#ov-strip button').forEach((b) => {
    b.classList.toggle('active', b === button);
    b.setAttribute('aria-pressed', String(b === button));
  });
}

async function openPictures(item) {
  const seq = ++picturesSeq;
  $('ov-title').textContent = item.path;
  $('ov-info').textContent = item.target ? `→ ${item.target}${item.reason ? `　${item.reason}` : ''}` : (item.reason ?? '');
  $('ov-main').replaceChildren(el('span', { className: 'muted', text: '读取中…' }));
  $('ov-strip').replaceChildren();
  $('ov-name').textContent = '';
  $('ov-open').hidden = true;
  if (!$('o-viewer').open) $('o-viewer').showModal();
  let pictures;
  try {
    pictures = (await api(`/api/organize/units/pictures?${new URLSearchParams({ root: view.root, path: item.path })}`)).pictures;
  } catch (err) {
    if (seq === picturesSeq) $('ov-main').replaceChildren(el('span', { className: 'muted', text: `读取失败：${err.message}` }));
    return;
  }
  if (seq !== picturesSeq) return;
  if (!pictures.length) {
    $('ov-main').replaceChildren(el('span', { className: 'muted', text: '这个包里没有能显示的图片' }));
    return;
  }
  $('ov-open').hidden = false;
  const buttons = pictures.map((picture) => {
    const thumb = el('img', { src: picture.thumb, alt: '', loading: 'lazy' });
    const button = el('button', { type: 'button', title: picture.name, 'aria-label': picture.name }, [thumb]);
    thumb.addEventListener('error', () => button.classList.add('broken'));
    button.addEventListener('click', () => showPicture(picture, button));
    return button;
  });
  $('ov-strip').hidden = pictures.length < 2;
  $('ov-strip').replaceChildren(...buttons);
  showPicture(pictures[0], buttons[0]);
}

function selectedPaths() {
  return [...document.querySelectorAll('.org-check:checked')].map((c) => c.dataset.path);
}

function init() {
  $('o-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = $('o-form');
    try {
      await post('/api/organize', { root: form.root.value, prefix: form.prefix.value.trim(), redo: form.redo.checked });
    } catch (err) {
      $('o-status').textContent = `没能开始：${err.message}`;
    }
    refresh();
  });
  $('o-tag').addEventListener('click', async () => {
    const form = $('o-form');
    try {
      await post('/api/organize/tags', { root: form.root.value, prefix: form.prefix.value.trim() });
      $('o-status').textContent = '打标签已提交，进度看左下角的「打标签」。';
      if (typeof refreshFilesBar === 'function') refreshFilesBar();
    } catch (err) {
      $('o-status').textContent = `没能开始打标签：${err.message}`;
    }
  });
  $('o-stop').addEventListener('click', async () => {
    $('o-status').textContent = '正在停止（等当前这个包问完）…';
    try { await post('/api/organize/stop', {}); } catch (err) { $('o-status').textContent = `没能停止：${err.message}`; }
    refresh();
  });
  $('o-category').addEventListener('change', () => { view.category = $('o-category').value; reload(); });
  let timer;
  $('o-q').addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(() => { view.q = $('o-q').value.trim(); reload(); }, 300); });
  $('o-all').addEventListener('change', () => {
    document.querySelectorAll('.org-check').forEach((c) => { c.checked = $('o-all').checked; });
  });
  $('o-accept').addEventListener('click', () => decide(selectedPaths(), 'accept').catch((err) => alert(err.message)));
  $('o-reject').addEventListener('click', () => decide(selectedPaths(), 'reject').catch((err) => alert(err.message)));
  $('o-redo').addEventListener('click', () => decide(selectedPaths(), 'redo').catch((err) => alert(err.message)));
  $('o-accept-all').addEventListener('click', () => acceptAll().catch((err) => alert(err.message)));
  $('ov-close').addEventListener('click', () => $('o-viewer').close());
  $('o-viewer').addEventListener('close', () => { picturesSeq += 1; $('ov-main').replaceChildren(); });
  $('o-more').addEventListener('click', () => load(false));
  $('o-go-moves').addEventListener('click', () => $('tab-moves').click());
  refresh();
}

init();
