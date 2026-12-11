'use strict';

// "扫描" task row: the scan the scanner service runs, start and stop. Loaded after
// common.js and shell.js.

const SCAN_POLL_MS = 5000;
// Idle, still look now and then: scheduled scans start on their own.
const SCAN_IDLE_POLL_MS = 15000;
// The scanner starts a requested scan within its 60 s minimum gap plus a poll.
const SCAN_START_TIMEOUT_MS = 2 * 60 * 1000;
const SCAN_PHASES = {
  walk: '查看文件', archives: '读取压缩包目录', previews: '生成压缩包预览',
  prune: '清理缩略图缓存', embed_text: '计算文字搜索向量', embed_image: '计算图片搜索向量',
};
const scanState = { busy: false, timer: 0, seq: 0, waitingSince: null };

// Which root and step a running scan is on, and how far it got.
function scanProgressText(status) {
  const where = status.root ? `${status.root}：` : '';
  const phase = SCAN_PHASES[status.phase];
  if (!phase) return `${finishedAt(status.started)} 开始`;
  const done = status.done.toLocaleString();
  if (status.total != null) return `${where}${phase} ${done}/${status.total.toLocaleString()}`;
  return status.phase === 'walk' ? `${where}${phase}，已看到 ${done} 个` : `${where}${phase}`;
}

// "1 小时 5 分", "12 分钟", "不到 1 分钟"
function duration(seconds) {
  const minutes = Math.floor(seconds / 60);
  if (minutes < 1) return '不到 1 分钟';
  if (minutes < 60) return `${minutes} 分钟`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
}

function scanTimeText(status) {
  if (status.elapsed == null) return '';
  const left = status.eta == null ? '' : `，这一步还要约 ${duration(status.eta)}`;
  return `，已用 ${duration(status.elapsed)}${left}`;
}

function scanText(status) {
  if (status.running && status.stopping) return '正在停止：处理完手上这个文件夹或压缩包就停…';
  if (status.running) return `正在扫描 ${scanProgressText(status)}${scanTimeText(status)}`;
  if (status.requested) return '已请求扫描，扫描器一分钟内会开始…';
  if (status.finished == null) {
    return status.ok === false ? '上次扫描中途断了（扫描器被强制退出？看扫描日志）' : '';
  }
  if (status.stopped) return `上次扫描：${finishedAt(status.finished)} 手动停止，已扫的保留，没扫完的下次接着扫`;
  const problem = status.ok === false ? '，有问题，看扫描日志' : '';
  return `上次扫描：${finishedAt(status.finished)} 完成${problem}`;
}

function showScanTask(text, busy, failed) {
  const row = $('task-scan');
  row.classList.toggle('busy', busy);
  row.classList.toggle('failed', failed);
  setTaskText($('scan-status'), text);
}

// Polls while a scan is pending or running; when it ends, the browse page reloads.
async function refreshScan(status) {
  clearTimeout(scanState.timer);
  const seq = ++scanState.seq;
  if (!status) {
    try {
      status = await getJson('/api/scan');
    } catch (err) {
      if (seq !== scanState.seq) return;
      showScanTask(`扫描状态未知：${err.message}`, false, true);
      scanState.timer = setTimeout(refreshScan, scanState.busy ? SCAN_POLL_MS : SCAN_IDLE_POLL_MS);
      return;
    }
    if (seq !== scanState.seq) return; // a newer refresh (e.g. the button) superseded this one
  }
  const waiting = status.requested && !status.running;
  scanState.waitingSince = waiting ? (scanState.waitingSince ?? Date.now()) : null;
  if (waiting && Date.now() - scanState.waitingSince > SCAN_START_TIMEOUT_MS) {
    scanState.busy = false;
    $('scan').hidden = false;
    showScanTask('扫描器没有响应：scanner 容器可能没在运行', false, true);
    scanState.timer = setTimeout(refreshScan, SCAN_IDLE_POLL_MS);
    return;
  }
  const busy = status.requested || status.running;
  if (scanState.busy && !busy) libraryChanged();
  scanState.busy = busy;
  $('scan').hidden = busy;
  $('scan-stop').hidden = !busy || Boolean(status.stopping);
  setBar($('scan-task-bar'), status.running, status.done ?? 0, status.total ?? 0);
  showScanTask(scanText(status) || '空闲', busy, status.ok === false && !status.stopped && !busy);
  scanState.timer = setTimeout(refreshScan, busy ? SCAN_POLL_MS : SCAN_IDLE_POLL_MS);
}

async function requestScan() {
  $('scan').hidden = true;
  scanState.waitingSince = null;
  try {
    // The header proves the request comes from this page (see api_scan_request).
    const resp = await fetch('/api/scan', { method: 'POST', headers: { 'X-Requested-With': 'fetch' } });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    await refreshScan(await resp.json());
  } catch (err) {
    $('scan').hidden = false;
    showScanTask(`请求扫描失败：${err.message}`, false, true);
  }
}

async function stopScan() {
  $('scan-stop').hidden = true;
  try {
    const resp = await fetch('/api/scan/stop', { method: 'POST', headers: { 'X-Requested-With': 'fetch' } });
    // 409: it ended meanwhile; the refresh below shows how.
    if (!resp.ok && resp.status !== 409) throw new Error(`HTTP ${resp.status}`);
    await refreshScan(resp.ok ? await resp.json() : undefined);
  } catch (err) {
    $('scan-stop').hidden = false;
    showScanTask(`没能停止：${err.message}`, true, true);
  }
}

$('scan').addEventListener('click', requestScan);
$('scan-stop').addEventListener('click', stopScan);
refreshScan();
