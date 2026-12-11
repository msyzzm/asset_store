'use strict';

// Every page's frame: the menu on the left, with the task rows at its foot (only the
// running, failed or waiting ones show there). The 任务 page lists all rows in its own
// #tasks-slot instead, and a page can take one row into a [data-task-slot] of its own.
// Also the tabs inside a page: the URL's #name says which one is open.
// Loaded after common.js and before the scripts that fill the rows.

const NAV_PAGES = [
  { href: '/', paths: ['/', '/index.html'], label: '浏览', icon: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>' },
  { href: '/external.html', paths: ['/external.html'], label: '获取素材', title: '外部网站搜索、链接下载、上传',
    icon: '<path d="M12 3v12"/><path d="M7 10l5 5 5-5"/><path d="M4 20h16"/>' },
  { href: '/organize.html', paths: ['/organize.html'], label: '整理', count: 'nav-organize-count', title: '整理建议、移动记录、加密包和待删除',
    icon: '<path d="M3 6h7l2 2h9v11H3z"/>' },
  { href: '/tasks.html', paths: ['/tasks.html'], label: '任务', title: '扫描、看图描述、打标签、文件操作',
    icon: '<path d="M4 6h16M4 12h10M4 18h7"/>' },
  { href: '/settings.html', paths: ['/settings.html'], label: '设置', title: '看图模型、语义搜索、网站账号、系统更新',
    icon: '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M5 19l2-2M17 7l2-2"/>' },
];

// Fixed markup, no data in it: the scripts after this one fill the rows in.
const TASK_ROWS = `
  <div id="task-scan" class="task">
    <span class="task-dot" aria-hidden="true"></span>
    <span class="task-name">扫描</span>
    <span id="scan-status" class="task-text" aria-live="polite"></span>
    <progress id="scan-task-bar" class="task-bar" max="1" value="0" hidden></progress>
    <span class="task-actions">
      <button id="scan" class="link-btn" type="button" title="NAS 上加了新素材后，点这里马上重新扫描">立即扫描</button>
      <button id="scan-stop" class="link-btn" type="button" hidden>停止</button>
    </span>
  </div>
  <div id="task-caption" class="task">
    <span class="task-dot" aria-hidden="true"></span>
    <span class="task-name">看图描述</span>
    <span id="caption-task-text" class="task-text" aria-live="polite"></span>
    <progress id="caption-task-bar" class="task-bar" max="1" value="0" hidden></progress>
    <span class="task-actions">
      <button id="caption-task-stop" class="link-btn" type="button" hidden>停止</button>
      <a class="link-btn task-open" href="/tasks.html#c-scope">打开</a>
    </span>
  </div>
  <div id="task-update" class="task">
    <span class="task-dot" aria-hidden="true"></span>
    <span class="task-name">更新</span>
    <span id="update-task-text" class="task-text"></span>
    <span class="task-actions">
      <button id="update-check" class="link-btn" type="button" hidden>检查</button>
      <button id="update-run" class="link-btn" type="button" hidden>更新</button>
      <button id="update-stop" class="link-btn" type="button" hidden>停止</button>
    </span>
  </div>
  <div id="task-organize" class="task">
    <span class="task-dot" aria-hidden="true"></span>
    <span class="task-name">整理</span>
    <span id="organize-task-text" class="task-text"></span>
    <span class="task-actions">
      <button id="organize-task-stop" class="link-btn" type="button" hidden>停止</button>
      <a class="link-btn task-open" href="/organize.html">打开</a>
    </span>
  </div>
  <div id="task-files" class="task">
    <span class="task-dot" aria-hidden="true"></span>
    <span class="task-name">文件操作</span>
    <span id="files-task-text" class="task-text" aria-live="polite"></span>
    <progress id="files-task-bar" class="task-bar" max="1" value="0" hidden></progress>
    <span class="task-actions">
      <a class="link-btn task-open" href="/organize.html#moves" title="移动、解包、修复、校验、删除的详情和停止">打开</a>
    </span>
  </div>
  <div id="task-downloads" class="task">
    <span class="task-dot" aria-hidden="true"></span>
    <span class="task-name">下载</span>
    <span id="downloads-task-text" class="task-text" aria-live="polite"></span>
    <progress id="downloads-task-bar" class="task-bar" max="1" value="0" hidden></progress>
    <span class="task-actions">
      <a class="link-btn task-open" href="/external.html#link" title="贴一个下载链接，下到素材库的 _下载 文件夹">打开</a>
    </span>
  </div>
  <div id="task-uploads" class="task">
    <span class="task-dot" aria-hidden="true"></span>
    <span class="task-name">上传</span>
    <span id="uploads-task-text" class="task-text" aria-live="polite"></span>
    <progress id="uploads-task-bar" class="task-bar" max="1" value="0" hidden></progress>
    <span class="task-actions">
      <a class="link-btn task-open" href="/external.html#upload" title="从这台电脑上传文件或文件夹到素材库的 _下载 文件夹">打开</a>
    </span>
  </div>
  <div id="task-tags" class="task" hidden>
    <span class="task-dot" aria-hidden="true"></span>
    <span class="task-name">打标签</span>
    <span id="tags-task-text" class="task-text" aria-live="polite"></span>
    <progress id="tags-task-bar" class="task-bar" max="1" value="0" hidden></progress>
    <span class="task-actions">
      <button id="tags-task-stop" class="link-btn" type="button" hidden>停止</button>
      <a class="link-btn task-open" href="/organize.html" title="在「整理 › 待审建议」给已分析、还没标签的包打标签">打开</a>
    </span>
  </div>`;

function navItem(page, current) {
  const link = el('a', { className: 'nav-item', href: page.href });
  if (page.title) link.title = page.title;
  if (current) link.setAttribute('aria-current', 'page');
  // The icons are fixed strings above, not data.
  link.insertAdjacentHTML('beforeend',
    `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">${page.icon}</svg>`);
  link.append(el('span', { className: 'nav-label', text: page.label }));
  if (page.count) link.append(el('span', { id: page.count, className: 'nav-count', hidden: '' }));
  return link;
}

function buildShell() {
  const path = location.pathname;
  const side = el('nav', { className: 'side', 'aria-label': '主菜单' });
  const brand = el('a', { className: 'side-brand', href: '/' });
  brand.insertAdjacentHTML('beforeend',
    '<span class="side-logo" aria-hidden="true"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 7l9-4 9 4-9 4-9-4z"/><path d="M3 12l9 4 9-4"/><path d="M3 17l9 4 9-4"/></svg></span>');
  brand.append('素材库');
  const nav = el('div', { className: 'side-nav' }, NAV_PAGES.map((p) => navItem(p, p.paths.includes(path))));

  const tasks = el('section', { id: 'tasks', className: 'tasks', 'aria-label': '任务' });
  tasks.insertAdjacentHTML('beforeend', TASK_ROWS);
  const foot = el('div', { className: 'side-tasks' }, [
    el('div', { className: 'side-label', text: '运行中' }),
    el('p', { className: 'tasks-idle', text: '没有运行中的任务' }),
  ]);
  side.append(brand, nav, foot);
  document.body.prepend(side);

  // Rows a page shows itself (系统更新 on 设置), then the rest: on the 任务 page, or in the menu
  for (const slot of document.querySelectorAll('[data-task-slot]')) {
    const row = tasks.querySelector(`#${slot.dataset.taskSlot}`);
    if (row) slot.append(row);
  }
  const slot = $('tasks-slot');
  if (slot) {
    slot.append(tasks);
    foot.hidden = true;
  } else {
    foot.append(tasks);
  }
  // A form that belongs to a row (看图描述's scope on the 任务 page) goes inside it
  for (const extra of document.querySelectorAll('[data-task-extra]')) {
    const row = $(extra.dataset.taskExtra);
    if (row) row.append(extra);
  }
}

// ---- tabs: [data-tabs] buttons with data-tab="name", panels with data-panel="name" ----

function showTab(name) {
  const tabs = [...document.querySelectorAll('[data-tab]')];
  if (!tabs.some((t) => t.dataset.tab === name)) return false;
  for (const tab of tabs) tab.setAttribute('aria-selected', String(tab.dataset.tab === name));
  for (const panel of document.querySelectorAll('[data-panel]')) panel.hidden = panel.dataset.panel !== name;
  document.dispatchEvent(new CustomEvent('tab-shown', { detail: name }));
  return true;
}

// #name opens that tab; #some-id opens the tab holding that element (old links such as
// /organize.html#m-title still land); anything else, the first tab.
function showTabFromUrl() {
  const name = decodeURIComponent(location.hash.slice(1));
  if (name && showTab(name)) return;
  const target = name ? document.getElementById(name) : null;
  const panel = target?.closest('[data-panel]');
  if (panel && showTab(panel.dataset.panel)) {
    target.scrollIntoView();
    return;
  }
  const first = document.querySelector('[data-tab]');
  if (first) showTab(first.dataset.tab);
}

function initTabs() {
  if (!document.querySelector('[data-tab]')) return;
  for (const tab of document.querySelectorAll('[data-tab]')) {
    tab.addEventListener('click', () => {
      history.replaceState(null, '', `#${tab.dataset.tab}`);
      showTab(tab.dataset.tab);
    });
  }
  window.addEventListener('hashchange', showTabFromUrl);
  showTabFromUrl();
}

buildShell();
initTabs();
