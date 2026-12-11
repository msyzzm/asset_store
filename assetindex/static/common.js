'use strict';

// Helpers every page uses: the menu's task rows (scan-bar.js, captions.js, update.js, ...)
// and the page scripts. Loaded first.

const $ = (id) => document.getElementById(id);
// The header proves a request comes from these pages (see the server's POST checks).
const PAGE_HEADERS = { 'X-Requested-With': 'fetch', 'Content-Type': 'application/json' };

// Filenames are untrusted: always set text via textContent, never innerHTML.
function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === 'text') node.textContent = value;
    else if (key === 'className') node.className = value;
    else node.setAttribute(key, value);
  }
  node.append(...children);
  return node;
}

function formatSize(bytes) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let n = bytes;
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return `${n.toFixed(i ? 1 : 0)} ${units[i]}`;
}

function finishedAt(epoch) {
  return new Date(epoch * 1000).toLocaleString('zh-CN', { hour12: false });
}

// Only touch text that changed: polls repeat it, and screen readers announce every write.
function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

// A task row's text: cut to two lines there, the whole of it on hover
function setTaskText(node, text) {
  setText(node, text);
  if (node.title !== text) node.title = text;
}

function setBar(bar, running, done, total) {
  bar.hidden = !running || !total;
  bar.max = Math.max(1, total);
  bar.value = done;
}

// On this page and not in a hidden tab
function isShown(node) {
  return Boolean(node) && node.offsetParent !== null;
}

async function errorText(resp) {
  try {
    const body = await resp.json();
    if (typeof body.detail === 'string') return body.detail;
  } catch { /* not JSON */ }
  return `HTTP ${resp.status}`;
}

async function modelFetch(url, options = {}) {
  const resp = await fetch(url, options);
  if (!resp.ok) throw new Error(await errorText(resp));
  return resp.json();
}

async function getJson(url) {
  const resp = await fetch(url);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

// A scan or a caption job finished: the browse page reloads what it shows.
function libraryChanged() {
  document.dispatchEvent(new Event('library-changed'));
}
