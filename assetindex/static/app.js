'use strict';

const PAGE_SIZE = 60;
const DEBOUNCE_MS = 300;
const BROWSER_IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg']);
const THUMB_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'tga', 'psd', 'tif', 'tiff']);
// Files whose thumbnail the server can render: images, plus ones carrying an image
// (.uasset editor thumbnail, .eps preview) and ones it draws (.svg, .hdr, .exr, 3D models).
const PREVIEW_EXTS = new Set([...THUMB_EXTS, 'uasset', 'eps', 'svg', 'hdr', 'exr', 'obj', 'fbx', 'glb', 'gltf']);
const KIND_LABELS = {
  image: '图片', audio: '音频', video: '视频', model: '模型',
  archive: '压缩包', unreal: 'Unreal', other: '其他',
};
// Hover delay: sweeping the mouse across the grid must not start dozens of thumbnail renders.
const HOVER_DELAY_MS = 150;
const HOVER_FPS = 12;
const MAX_HOVER_FRAMES = 24;
const PLAY_FPS = 12;
const MAX_PLAY_FRAMES = 120;
const ENTRY_PAGE_SIZE = 100;
// Sounds inside a zip/rar/7z the server plays through /entries/{id}/audio; a .unitypackage can't.
const AUDIO_EXTS = new Set(['mp3', 'wav', 'ogg', 'flac', 'm4a', 'aac', 'aif', 'aiff']);
const ENGINE_LABELS = { unreal: 'UE', unity: 'Unity', daz: 'DAZ' };
const MODEL_EXTS = new Set(['fbx']);
// Parsing runs on the main thread; bigger files would freeze the tab for many seconds.
const MAX_MODEL_BYTES = 64 * 1024 * 1024;

// /api/agent/packs gives at most 50 a page.
const PACK_PAGE_SIZE = 48;
const DIM_LABELS = { '2D': '2D', '3D': '3D', audio: '音频' };

const state = { q: '', kind: '', view: 'packs', prefix: '', cat: '', angle: '', style: '', sort: '', offset: 0, requestSeq: 0, viewerSeq: 0, stopPlayer: null, stopModel: null };
const frameCache = new Map();
// Only one card plays at a time; a re-rendered grid never fires mouseleave, so stop it explicitly.
let stopHover = null;

function dirname(relPath) {
  const cut = relPath.lastIndexOf('/');
  return cut < 0 ? '' : relPath.slice(0, cut);
}

// mtime in the URL: thumbnails are cached for a week, so a changed file needs a new URL;
// so does an archive's cover redone at a newer sheet version.
function thumbUrl(item) {
  const sheet = item.sheet_version ? `.${item.sheet_version}` : '';
  return `/api/files/${item.id}/thumb?v=${Math.trunc(item.mtime)}${sheet}`;
}

function extBadge(item) {
  return el('span', { className: 'ext', text: item.ext || '?' });
}

function thumbFor(item) {
  // Archives show a contact sheet built at scan time (sheet === 1), if any.
  const hasThumb = item.kind === 'archive' ? item.sheet === 1 : PREVIEW_EXTS.has(item.ext);
  if (!hasThumb) return extBadge(item);
  const img = el('img', { src: thumbUrl(item), loading: 'lazy', alt: '' });
  img.addEventListener('error', () => img.replaceWith(extBadge(item)), { once: true });
  return img;
}

function isSequence(item) {
  return item.frames > 1;
}

function sample(list, max) {
  if (list.length <= max) return list;
  return Array.from({ length: max }, (_, i) => list[Math.floor((i * list.length) / max)]);
}

function fetchFrames(id) {
  if (!frameCache.has(id)) {
    const pending = fetch(`/api/files/${id}/frames`)
      .then((resp) => {
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        return resp.json();
      })
      .then((body) => body.frames);
    pending.catch(() => frameCache.delete(id));
    frameCache.set(id, pending);
  }
  return frameCache.get(id);
}

// Cycles through urls, skipping frames not loaded yet so playback never flashes blank.
// Returns a stop function that also cancels pending downloads.
function startFlipbook(urls, fps, onFrame, startAt = 0) {
  const ready = new Array(urls.length).fill(false);
  const loaders = urls.map((url, i) => {
    const pre = new Image();
    pre.onload = () => { ready[i] = true; };
    pre.src = url;
    return pre;
  });
  let current = startAt - 1;
  const timer = setInterval(() => {
    for (let step = 1; step <= urls.length; step += 1) {
      const next = (current + step) % urls.length;
      if (ready[next]) { current = next; onFrame(next); return; }
    }
  }, 1000 / fps);
  return () => {
    clearInterval(timer);
    loaders.forEach((pre, i) => { if (!ready[i]) pre.src = ''; });
  };
}

function attachHoverPlayback(node, img, item) {
  let token = 0;
  let delay = null;
  const stop = () => {
    token += 1;
    clearTimeout(delay);
    stopFlipbook?.();
    stopFlipbook = null;
    img.src = thumbUrl(item);
  };
  let stopFlipbook = null;
  node.addEventListener('mouseenter', () => {
    stopHover?.();
    stopHover = stop;
    const mine = ++token;
    delay = setTimeout(async () => {
      let frames;
      try { frames = await fetchFrames(item.id); } catch { return; }
      if (mine !== token) return; // mouse left (or re-entered) while frames were loading
      const urls = sample(frames, MAX_HOVER_FRAMES).map(thumbUrl);
      stopFlipbook = startFlipbook(urls, HOVER_FPS, (k) => { img.src = urls[k]; });
    }, HOVER_DELAY_MS);
  });
  node.addEventListener('mouseleave', () => {
    stop();
    if (stopHover === stop) stopHover = null;
  });
}

function engineLabel(item) {
  const name = ENGINE_LABELS[item.engine];
  if (!name) return '';
  return item.engine_version ? `${name} ${item.engine_version}` : name;
}

function basename(path) {
  return path.slice(path.lastIndexOf('/') + 1);
}

// Format, size, and for an archive how many files it holds: "ZIP  39.0 MB      688 个文件".
function metaLine(item) {
  const parts = [
    el('span', { className: 'ext-tag', text: item.ext || KIND_LABELS[item.kind] || '' }),
    el('span', { className: 'num', text: formatSize(item.size) }),
  ];
  if (item.entry_count) parts.push(el('span', { className: 'count', text: `${item.entry_count.toLocaleString('zh-CN')} 个文件` }));
  return el('div', { className: 'meta' }, parts);
}

function card(item) {
  const thumb = thumbFor(item);
  const thumbBox = el('div', { className: 'thumb' }, [thumb]);
  if (isSequence(item)) thumbBox.append(el('span', { className: 'seq-badge', text: `▶ ${item.frames} 张` }));
  const engine = engineLabel(item);
  if (engine) thumbBox.append(el('span', { className: `engine-badge ${item.engine}`, text: engine }));
  const hits = (item.hits ?? []).map((hit) => el('div', { className: 'hit', title: hit, text: `包内：${basename(hit)}` }));
  const title = item.caption ? `${item.rel_path}\n${item.caption}` : item.rel_path;
  const node = el('button', { className: 'card', type: 'button', title }, [
    thumbBox,
    el('div', { className: 'name', text: item.name }),
    el('div', { className: 'path', text: `${item.root}:/${dirname(item.rel_path)}` }),
    metaLine(item),
    ...hits,
  ]);
  node.addEventListener('click', () => openViewer(item));
  if (isSequence(item) && thumb.tagName === 'IMG') attachHoverPlayback(node, thumb, item);
  return node;
}

// ---- search by pack: one card per pack (a folder, or an archive with its previews) ----

function packThumb(pack) {
  const badge = () => el('span', { className: 'ext', text: pack.kind === 'folder' ? '文件夹' : basename(pack.name).split('.').pop() });
  if (!pack.links.thumb) return badge();
  const img = el('img', { src: pack.links.thumb, loading: 'lazy', alt: '' });
  img.addEventListener('error', () => img.replaceWith(badge()), { once: true });
  return img;
}

function packTags(pack) {
  const tags = [];
  if (pack.dim) tags.push(DIM_LABELS[pack.dim] ?? pack.dim);
  if (pack.tags?.style) tags.push(pack.tags.style);
  if (pack.tags?.view && pack.tags.view !== '不限') tags.push(pack.tags.view);
  return tags.map((t) => el('span', { className: 'pack-tag', text: t }));
}

function packWhy(pack) {
  if (pack.match === 'meaning') return [el('div', { className: 'hit', text: '按意思找到' })];
  if (pack.match !== 'inside') return [];
  const more = pack.hit_count > pack.hits.length ? `（共 ${pack.hit_count} 个）` : '';
  return pack.hits.slice(0, 2).map((hit, i) => el('div', {
    className: 'hit', title: hit, text: `包内：${basename(hit)}${i === 0 ? more : ''}`,
  }));
}

function packCard(pack) {
  const thumbBox = el('div', { className: 'thumb' }, [packThumb(pack)]);
  const engine = ENGINE_LABELS[pack.engine];
  if (engine) thumbBox.append(el('span', { className: `engine-badge ${pack.engine}`, text: engine }));
  const themes = pack.tags?.themes?.length ? `\n题材：${pack.tags.themes.join('、')}` : '';
  const node = el('button', { className: 'card', type: 'button', title: `${pack.path}${pack.caption ? `\n${pack.caption}` : ''}${themes}` }, [
    thumbBox,
    el('div', { className: 'name', text: pack.name }),
    el('div', { className: 'path', text: pack.category }),
    el('div', { className: 'meta' }, [
      ...packTags(pack),
      el('span', { className: 'num', text: formatSize(pack.size) }),
      el('span', { className: 'count', text: `${pack.files.toLocaleString('zh-CN')} 个文件` }),
    ]),
    ...packWhy(pack),
  ]);
  node.addEventListener('click', () => openPack(pack));
  return node;
}

// A folder pack lists what it holds; an archive (or a lone file, or a folder that only
// holds one archive: pack.id is that archive) opens as in the file list.
async function openPack(pack) {
  if (pack.kind === 'folder' && !pack.id) {
    $('q').value = '';
    state.kind = '';
    state.prefix = pack.path.slice(pack.path.indexOf(':/') + 2);
    setView('files');
    return;
  }
  const seq = state.requestSeq;
  try {
    const resp = await fetch(`/api/files/${pack.id}/card`);
    if (!resp.ok) throw new Error(resp.status === 404 ? '索引里没有这个文件，等扫描更新' : `HTTP ${resp.status}`);
    const item = await resp.json();
    if (seq === state.requestSeq) openViewer(item);  // not after a new search
  } catch (err) {
    if (seq === state.requestSeq) $('summary').textContent = `打不开这个包：${err.message}`;
  }
}

async function loadPacks(reset, seq, offset) {
  const params = new URLSearchParams({ q: state.q, limit: PACK_PAGE_SIZE, offset });
  if (state.cat) params.set('category', state.cat);
  if (state.angle) params.set('view', state.angle);
  if (state.style) params.set('style', state.style);
  if (state.sort) params.set('sort', state.sort);
  let body;
  try {
    const resp = await fetch(`/api/agent/packs?${params}`);
    if (!resp.ok) {
      const detail = await resp.json().then((b) => b.detail, () => null);
      throw new Error(typeof detail === 'string' ? detail : `HTTP ${resp.status}`);
    }
    body = await resp.json();
  } catch (err) {
    if (seq === state.requestSeq) $('summary').textContent = `搜索失败：${err.message}`;
    return;
  }
  if (seq !== state.requestSeq) return;
  if (reset) {
    stopHover?.();
    stopHover = null;
    $('grid').replaceChildren();
  }
  $('grid').append(...body.packs.map(packCard));
  state.offset = offset + body.packs.length;
  const note = body.note ? `（${body.note}）` : '';
  $('summary').textContent = body.total ? `共 ${body.total} 个素材包${note}` : `没有找到匹配的素材包${note}`;
  $('more').hidden = state.offset >= body.total;
}

function showView() {
  const packs = state.view === 'packs';
  $('view-packs').setAttribute('aria-pressed', String(state.view === 'packs'));
  $('view-files').setAttribute('aria-pressed', String(state.view === 'files'));
  $('kinds').hidden = packs;  // types are for files; a pack holds many
  $('pack-filters').hidden = !packs;
  for (const [id, value] of [['f-cat', state.cat], ['f-view', state.angle], ['f-style', state.style]]) {
    $(id).value = value;
    $(id).classList.toggle('on', Boolean(value));
  }
  $('f-sort').value = state.sort;
  $('f-sort').classList.toggle('on', Boolean(state.sort));
}

// The folders and tags the pack page filters by; a folder's options are indented under its parent.
async function loadFacets() {
  let facets;
  try {
    const resp = await fetch('/api/packs/facets');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    facets = await resp.json();
  } catch (err) {
    $('f-note').textContent = `筛选项没加载出来：${err.message}`;
    return;
  }
  const option = (value, text) => el('option', { value }, [text]);
  $('f-cat').append(...facets.categories.map((c) => {
    const depth = c.path.split('/').length - 1;
    // The whole path: once chosen, "Environments" alone would not say 2D or 3D.
    return option(c.path, `${'　'.repeat(depth)}${c.path}（${c.count}）`);
  }));
  $('f-view').append(...facets.views.map((v) => option(v.value, `${v.value}（${v.count}）`)));
  $('f-style').append(...facets.styles.map((s) => option(s.value, `${s.value}（${s.count}）`)));
  // View and style only find tagged packs: say how many, and where to tag the rest.
  $('f-note').replaceChildren(`视角、画风只筛已打标签的 ${facets.tagged} 个包，`,
    el('a', { href: '/organize.html' }, ['去「整理」补打']));
  showView();  // the URL's choices, now that their options exist
}

function setFilter(key, value) {
  state[key] = value;
  search();
}

function setView(view) {
  state.view = view;
  if (view === 'packs') state.prefix = '';  // back to searching, out of the pack being browsed
  search(true);  // a page of its own: the back button returns to the previous one
}

async function load(reset) {
  const seq = ++state.requestSeq;
  const offset = reset ? 0 : state.offset;
  showView();
  if (state.view === 'packs') {  // an empty box browses every pack
    await loadPacks(reset, seq, offset);
    return;
  }
  const params = new URLSearchParams({ q: state.q, limit: PAGE_SIZE, offset });
  if (state.prefix) params.set('prefix', state.prefix);
  if (state.kind) params.set('kind', state.kind);
  if (state.sort) params.set('sort', state.sort);

  let body;
  try {
    const resp = await fetch(`/api/search?${params}`);
    if (!resp.ok) {
      const detail = await resp.json().then((b) => b.detail, () => null);
      throw new Error(typeof detail === 'string' ? detail : `HTTP ${resp.status}`);
    }
    body = await resp.json();
  } catch (err) {
    if (seq === state.requestSeq) $('summary').textContent = `搜索失败：${err.message}`;
    return;
  }
  if (seq !== state.requestSeq) return; // a newer search superseded this one

  if (reset) {
    stopHover?.();
    stopHover = null;
    $('grid').replaceChildren();
  }
  $('grid').append(...body.items.map(card));
  state.offset = offset + body.items.length;
  const where = state.prefix ? `「${basename(state.prefix)}」里` : '';
  $('summary').textContent = body.total ? `${where}共 ${body.total} 个${where ? '文件' : '结果'}` : '没有找到匹配的素材';
  $('more').hidden = state.offset >= body.total;
}

// push: a new history entry (changing view, opening a folder); otherwise the current one
// is rewritten (typing, filters), so back does not step through every keystroke.
function syncUrl(push) {
  const params = new URLSearchParams();
  if (state.q) params.set('q', state.q);
  if (state.kind) params.set('kind', state.kind);
  if (state.view === 'files') params.set('view', 'files');
  if (state.prefix) params.set('prefix', state.prefix);
  if (state.cat) params.set('cat', state.cat);
  if (state.angle) params.set('angle', state.angle);
  if (state.style) params.set('style', state.style);
  if (state.sort) params.set('sort', state.sort);
  const query = params.toString();
  const url = query ? `?${query}` : location.pathname;
  if (push && url !== (location.search || location.pathname)) history.pushState(null, '', url);
  else history.replaceState(null, '', url);
}

function search(push = false) {
  state.q = $('q').value.trim();
  // Hide "more" until the new results land, or a click would page the new query onto the old grid.
  state.offset = 0;
  $('more').hidden = true;
  syncUrl(push);
  load(true);
}

function previewThumb(item) {
  const img = el('img', { src: thumbUrl(item), alt: item.name });
  // e.g. an .eps without an embedded preview: say so instead of showing a broken image.
  img.addEventListener('error', () => img.replaceWith(el('p', { className: 'muted', text: '这个文件没有可显示的预览' })), { once: true });
  return img;
}

function previewFor(item) {
  const raw = `/api/files/${item.id}/raw`;
  if (item.kind === 'image' && BROWSER_IMAGE_EXTS.has(item.ext)) return el('img', { src: raw, alt: item.name });
  if (item.kind === 'image' && PREVIEW_EXTS.has(item.ext)) return previewThumb(item);
  if (item.kind === 'audio') return el('audio', { src: raw, controls: '', preload: 'metadata' });
  if (item.kind === 'video') return el('video', { src: raw, controls: '', preload: 'metadata' });
  if (item.kind === 'archive') return archivePanel(item);
  if (MODEL_EXTS.has(item.ext)) return modelPanel(item);
  return el('p', { className: 'muted', text: '该类型暂不支持预览' });
}

function stopModel() {
  state.stopModel?.();
  state.stopModel = null;
}

// three.js (~700 KB) is fetched on first use only.
function modelPanel(item) {
  if (item.size > MAX_MODEL_BYTES) {
    return el('p', { className: 'muted', text: `模型超过 ${formatSize(MAX_MODEL_BYTES)}，请下载后查看` });
  }
  const stage = el('div', { className: 'model-stage' });
  const status = el('span', { className: 'muted model-status', text: '加载 3D 预览…' });
  const toolbar = el('div', { className: 'model-toolbar' });
  const hint = el('span', { className: 'muted', text: '左键旋转 · 右键平移 · 滚轮缩放' });
  const onStatus = (text, isError = false) => {
    status.textContent = text;
    status.classList.toggle('error', isError);
  };
  const viewerSeq = state.viewerSeq;
  import('./model-viewer.js')
    .then(({ mountModelViewer }) => {
      if (viewerSeq !== state.viewerSeq) return; // dialog closed or another file opened meanwhile
      state.stopModel = mountModelViewer(stage, `/api/files/${item.id}/raw`, onStatus, toolbar, MAX_MODEL_BYTES);
    })
    .catch((err) => onStatus(`3D 预览加载失败：${err.message}`, true));
  return el('div', { className: 'model-panel' }, [stage, el('div', { className: 'model-bar' }, [toolbar, status, hint])]);
}

function archiveSummary(archive, total, filtered) {
  if (!archive) return '包内容尚未索引，下次扫描后可见';
  if (archive.status === 'error') return `无法读取包内容：${archive.error ?? '未知错误'}`;
  const parts = [];
  const engine = engineLabel(archive);
  if (engine) parts.push(archive.engine_version ? `${engine}（版本按目录名推断）` : engine);
  parts.push(filtered ? `匹配 ${total} / ${archive.entry_count} 个文件` : `${archive.entry_count} 个文件`);
  if (archive.truncated) parts.push('文件过多，只索引了一部分');
  return parts.join(' · ');
}

function entryIcon(entry) {
  return el('span', { className: 'entry-icon', text: entry.ext || '' });
}

// unitypackage: Unity's own asset preview; zip/rar/7z: the image itself, extracted on demand.
function entryThumb(item, entry) {
  const hasThumb = item.ext === 'unitypackage' ? entry.has_preview : PREVIEW_EXTS.has(entry.ext);
  if (!hasThumb) return entryIcon(entry);
  const url = `/api/files/${item.id}/entries/${entry.id}/thumb?v=${Math.trunc(item.mtime)}`;
  const img = el('img', { className: 'entry-thumb', loading: 'lazy', alt: '', src: url });
  const button = el('button', { type: 'button', className: 'entry-thumb-btn', title: '看大图', 'aria-label': `看大图：${entry.path}` }, [img]);
  button.addEventListener('click', () => openEntryPicture(entry, `${url}&size=large`));
  img.addEventListener('error', () => button.replaceWith(entryIcon(entry)), { once: true });
  return button;
}

// The large view sits on top of the pack's dialog, so closing it goes back to the list as it was.
function openEntryPicture(entry, url) {
  const img = el('img', { src: url, alt: entry.path });
  img.addEventListener('error', () => img.replaceWith(el('p', { className: 'muted', text: '这张图显示不出来' })), { once: true });
  $('ev-name').textContent = entry.path;
  $('ev-preview').replaceChildren(img);
  $('entry-viewer').showModal();
}

// One sound at a time: { audio, button } of the row playing now.
let entryAudio = null;

function stopEntryAudio() {
  const playing = entryAudio;
  if (!playing) return;
  entryAudio = null;
  playing.audio.pause();
  // Drop the source too, or the browser keeps fetching the rest of the sound.
  playing.audio.removeAttribute('src');
  playing.audio.load();
  playing.button.classList.remove('playing');
  playing.button.textContent = '▶';
  playing.button.title = '试听';
}

// Clicking the row that plays stops it; any other row takes over.
function entryPlayButton(item, entry) {
  const button = el('button', {
    type: 'button', className: 'entry-icon entry-play', title: '试听', 'aria-label': `试听：${entry.path}`, text: '▶',
  });
  button.addEventListener('click', () => {
    const wasPlaying = entryAudio?.button === button;
    stopEntryAudio();
    if (wasPlaying) return;
    const audio = new Audio(`/api/files/${item.id}/entries/${entry.id}/audio`);
    entryAudio = { audio, button };
    button.classList.add('playing');
    button.textContent = '■';
    button.title = '停止';
    audio.addEventListener('ended', () => { if (entryAudio?.audio === audio) stopEntryAudio(); });
    audio.addEventListener('error', () => {
      if (entryAudio?.audio !== audio) return;
      stopEntryAudio();
      button.textContent = '✕';
      button.title = '这个音频放不出来';
    });
    // A failed load rejects here too; the error listener above reports it.
    audio.play().catch(() => {});
  });
  return button;
}

function entryRow(item, entry) {
  const playable = item.ext !== 'unitypackage' && AUDIO_EXTS.has(entry.ext);
  return el('li', {}, [
    playable ? entryPlayButton(item, entry) : entryThumb(item, entry),
    el('span', { className: 'entry-path', title: entry.path, text: entry.path }),
    el('span', { className: 'muted', text: formatSize(entry.size) }),
  ]);
}

// Contents of an archive, filterable and paged. Prefilled with the search query when
// the card was found through its contents.
function archivePanel(item) {
  const filter = el('input', { type: 'search', className: 'entry-filter', placeholder: '筛选包内文件' });
  const summary = el('p', { className: 'muted entry-summary' });
  const list = el('ul', { className: 'entries' });
  const more = el('button', { className: 'btn secondary', type: 'button', text: '加载更多' });
  more.hidden = true;
  // Only terms the archive's own path doesn't contain: those matched its contents.
  const path = item.rel_path.toLowerCase();
  const inner = state.q.split(/\s+/).filter((t) => t && !path.includes(t.toLowerCase()));
  filter.value = item.hits?.length ? inner.join(' ') : '';
  const viewerSeq = state.viewerSeq;
  let offset = 0;
  let requestSeq = 0;

  async function loadEntries(reset) {
    const seq = ++requestSeq;
    const start = reset ? 0 : offset;
    const params = new URLSearchParams({ q: filter.value.trim(), limit: ENTRY_PAGE_SIZE, offset: start });
    let body;
    try {
      const resp = await fetch(`/api/files/${item.id}/entries?${params}`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      body = await resp.json();
    } catch (err) {
      if (seq === requestSeq) summary.textContent = `包内容加载失败：${err.message}`;
      return;
    }
    if (seq !== requestSeq || viewerSeq !== state.viewerSeq) return;
    if (reset) { stopEntryAudio(); list.replaceChildren(); }
    list.append(...body.entries.map((entry) => entryRow(item, entry)));
    offset = start + body.entries.length;
    summary.textContent = archiveSummary(body.archive, body.total, Boolean(filter.value.trim()));
    more.hidden = offset >= body.total;
  }

  let timer;
  filter.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(() => loadEntries(true), DEBOUNCE_MS); });
  more.addEventListener('click', () => loadEntries(false));
  loadEntries(true);
  return el('div', { className: 'archive-panel' }, [filter, summary, list, more]);
}

function metaRows(item) {
  const rows = [
    ['位置', `${item.root}:/${item.rel_path}`],
    ['类型', `${KIND_LABELS[item.kind] ?? item.kind}（.${item.ext}）`],
    ['大小', formatSize(item.size)],
    ['修改时间', new Date(item.mtime * 1000).toLocaleString('zh-CN')],
  ];
  if (isSequence(item)) rows.push(['序列', `${item.frames} 张（拖动滑块逐张查看，下载当前张）`]);
  if (item.caption) rows.push(['画面描述', item.caption]);
  return rows.flatMap(([k, v]) => [el('dt', { text: k }), el('dd', { text: v })]);
}

function setCurrentFile(file) {
  $('v-download').href = `/api/files/${file.id}/download`;
  $('v-copy').onclick = () => copyPath(`${file.root}:/${file.rel_path}`);
}

function stopPlayer() {
  state.stopPlayer?.();
  state.stopPlayer = null;
}

function frameUrl(file) {
  return BROWSER_IMAGE_EXTS.has(file.ext) ? `/api/files/${file.id}/raw` : thumbUrl(file);
}

function sequencePlayer(frames) {
  const img = el('img', { alt: '' });
  const toggle = el('button', { className: 'btn secondary', type: 'button' });
  const slider = el('input', {
    type: 'range', min: '0', max: String(frames.length - 1), value: '0', 'aria-label': '帧',
  });
  const label = el('span', { className: 'muted frame-label' });
  const playable = sample(frames.map((_, i) => i), MAX_PLAY_FRAMES);
  let currentIndex = 0;

  const show = (i) => {
    const file = frames[i];
    currentIndex = i;
    img.src = frameUrl(file);
    slider.value = String(i);
    label.textContent = `${i + 1} / ${frames.length} · ${file.name}`;
    setCurrentFile(file);
  };
  const pause = () => { stopPlayer(); toggle.textContent = '播放'; };
  const play = () => {
    stopPlayer();
    const urls = playable.map((i) => frameUrl(frames[i]));
    // Resume from the frame the slider is on instead of jumping back to the start.
    const resumeAt = Math.max(0, playable.findIndex((i) => i >= currentIndex));
    state.stopPlayer = startFlipbook(urls, PLAY_FPS, (k) => show(playable[k]), resumeAt);
    toggle.textContent = '暂停';
  };
  toggle.addEventListener('click', () => (state.stopPlayer ? pause() : play()));
  slider.addEventListener('input', () => { pause(); show(Number(slider.value)); });

  show(0);
  play();
  return el('div', { className: 'player' }, [
    img,
    el('div', { className: 'player-controls' }, [toggle, slider, label]),
  ]);
}

async function openViewer(item) {
  const seq = ++state.viewerSeq;
  stopPlayer();
  stopModel();
  stopEntryAudio();
  $('v-name').textContent = item.name;
  $('v-preview').replaceChildren(previewFor(item));
  $('v-meta').replaceChildren(...metaRows(item));
  setCurrentFile(item);
  $('v-copy').textContent = '复制路径';
  $('viewer').showModal();
  if (!isSequence(item)) return;

  let frames;
  try {
    frames = await fetchFrames(item.id);
  } catch {
    return; // keep the single-image preview
  }
  if (seq !== state.viewerSeq || !$('viewer').open) return;
  $('v-preview').replaceChildren(sequencePlayer(frames));
}

async function copyPath(text) {
  let copied = false;
  try {
    // Clipboard API needs a secure context (https or localhost): not this LAN http page.
    await navigator.clipboard.writeText(text);
    copied = true;
  } catch {
    copied = copyBySelection(text);
  }
  $('v-copy').textContent = copied ? '已复制' : '复制失败，请手动选中上方路径';
}

// The old way, which plain http still allows: select a hidden textarea and copy.
// It goes inside the open dialog: a modal dialog makes the rest of the page inert.
function copyBySelection(text) {
  const area = el('textarea', { readOnly: true });
  area.value = text;
  area.style.cssText = 'position:fixed;top:0;left:0;opacity:0;';
  $('viewer').append(area);
  area.select();
  try {
    return document.execCommand('copy');
  } catch {
    return false;
  } finally {
    area.remove();
  }
}

// The library by kind, biggest first; each count is also the filter for that kind.
function kindButton(kind, label, count) {
  const button = el('button', { className: 'kind', type: 'button', 'aria-pressed': String(state.kind === kind) }, [
    el('span', { text: label }),
    ...(count == null ? [] : [el('span', { className: 'num', text: count.toLocaleString('zh-CN') })]),
  ]);
  button.dataset.kind = kind;
  button.addEventListener('click', () => {
    if (state.kind === kind) return;
    state.kind = kind;
    $('kinds').querySelectorAll('.kind').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.kind === kind)));
    search();
  });
  return button;
}

async function loadStats() {
  try {
    const resp = await fetch('/api/stats');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const stats = await resp.json();
    const kinds = Object.entries(stats).filter(([, n]) => n > 0).sort((a, b) => b[1] - a[1]);
    if (state.kind && !kinds.some(([kind]) => kind === state.kind)) kinds.push([state.kind, 0]);  // from the URL
    // Rebuilt after every scan: keep keyboard focus on the same kind.
    const focused = $('kinds').contains(document.activeElement) ? document.activeElement.dataset.kind : null;
    $('kinds').replaceChildren(
      kindButton('', '全部'),
      ...kinds.map(([kind, n]) => kindButton(kind, KIND_LABELS[kind] ?? kind, n)),
    );
    if (focused != null) $('kinds').querySelector(`.kind[data-kind="${CSS.escape(focused)}"]`)?.focus();
  } catch (err) {
    // Keep the buttons already shown (the active filter stays visible); add the buttons
    // a filter needs only if there are none yet.
    $('kinds').querySelector('.error')?.remove();
    if (!$('kinds').querySelector('.kind')) {
      $('kinds').append(kindButton('', '全部'));
      if (state.kind) $('kinds').append(kindButton(state.kind, KIND_LABELS[state.kind] ?? state.kind));
    }
    $('kinds').append(el('span', { className: 'error', text: `统计加载失败：${err.message}` }));
  }
}

function readUrl() {
  const params = new URLSearchParams(location.search);
  $('q').value = params.get('q') ?? '';
  state.kind = params.get('kind') ?? '';
  state.view = params.get('view') === 'files' ? 'files' : 'packs';
  state.prefix = params.get('prefix') ?? '';
  state.cat = params.get('cat') ?? '';
  state.angle = params.get('angle') ?? '';
  state.style = params.get('style') ?? '';
  state.sort = params.get('sort') === 'new' ? 'new' : '';
}

// Back/forward: show the page that history entry stands for, without writing the URL again.
function onHistory() {
  readUrl();
  state.q = $('q').value.trim();
  state.offset = 0;
  $('more').hidden = true;
  $('kinds').querySelectorAll('.kind').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.kind === state.kind)));
  load(true);
}

function init() {
  readUrl();
  window.addEventListener('popstate', onHistory);
  $('f-cat').addEventListener('change', (e) => setFilter('cat', e.target.value));
  $('f-view').addEventListener('change', (e) => setFilter('angle', e.target.value));
  $('f-style').addEventListener('change', (e) => setFilter('style', e.target.value));
  $('f-sort').addEventListener('change', (e) => setFilter('sort', e.target.value));
  $('view-packs').addEventListener('click', () => setView('packs'));
  $('view-files').addEventListener('click', () => setView('files'));

  let timer;
  // Typing a new search leaves the pack being browsed.
  $('q').addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(() => { state.prefix = ''; search(); }, DEBOUNCE_MS);
  });
  $('more').addEventListener('click', () => load(false));
  $('v-close').addEventListener('click', () => $('viewer').close());
  $('ev-close').addEventListener('click', () => $('entry-viewer').close());
  $('entry-viewer').addEventListener('close', () => $('ev-preview').replaceChildren());
  // Clearing the preview stops audio/video playback when the dialog closes.
  $('viewer').addEventListener('close', () => {
    state.viewerSeq += 1; // drop a frames response still in flight
    stopPlayer();
    stopModel();
    stopEntryAudio();
    $('v-preview').replaceChildren();
  });

  // A scan or a caption job finished: new numbers, and new results unless paged further down
  document.addEventListener('library-changed', () => {
    loadStats();
    if (state.offset <= PAGE_SIZE) search();
  });

  loadStats();
  loadFacets();
  search();
}

init();
