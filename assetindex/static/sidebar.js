'use strict';

// The 任务 menu item lists every task, idle ones too; otherwise the menu's foot shows only
// running, failed or waiting ones. The choice is remembered in this browser.
(() => {
  const KEY = 'side-all-tasks';
  const side = document.querySelector('.side');
  const toggle = document.getElementById('tasks-toggle');

  const show = (all) => {
    side.classList.toggle('all-tasks', all);
    toggle.setAttribute('aria-expanded', String(all));
  };

  let all = false;
  try { all = localStorage.getItem(KEY) === '1'; } catch { /* storage blocked: start with running tasks only */ }
  show(all);

  toggle.addEventListener('click', () => {
    all = !all;
    show(all);
    try { localStorage.setItem(KEY, all ? '1' : '0'); } catch { /* storage blocked: not remembered */ }
  });
})();
