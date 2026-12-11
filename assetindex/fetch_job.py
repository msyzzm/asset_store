"""The fetcher service's work: hand queued downloads to aria2, follow them, and put each
finished file in the root's _下载 folder, where a scan picks it up and the organizer
proposes where it belongs, like any other pack.

Each download gets a folder of its own, _下载/.partial/<id>/, which scans skip. aria2
names the file inside from the response, so a pasted link needs no name. The table is
the record of what runs: aria2 forgets everything when the container restarts (an
update), so an active download it does not know is handed to it again, into the same
folder, and aria2 picks up where the file ended.

The web server changes rows too (cancel, retry), so every change here is conditional on
the state it was read in: a download cancelled meanwhile is never started or revived.

Nothing caps a download's size; one whose size is known is refused only when the storage
has no room for it. A file identical to one already in the library is kept and marked
a duplicate: the user decides. That check reads whole files, so it runs on a thread of
its own and never holds up the queue.
"""

import logging
import re
import shutil
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from assetindex import downloads, scan_request
from assetindex.aria2 import Aria2, Aria2Error, Aria2Unreachable
from assetindex.categories import DOWNLOADS, PARTIAL
from assetindex.config import Settings
from assetindex.db import connect
from assetindex.dupes import file_hash
from assetindex.organize_apply import move_no_replace
from assetindex.unpack import free_bytes

log = logging.getLogger(__name__)

USER_AGENT = "assetindex-fetcher/1.0 (self-hosted game asset library)"
FREE_MARGIN = 1024**3  # left free on the storage after a download
MAX_TWIN_CHECKS = 50  # same-size files hashed when looking for a twin
MAX_NAME_BYTES = 200
HTML_SNIFF_BYTES = 512
BUNDLE_GID = "parts"  # downloads.gid of a download of several files: aria2 holds each part's gid
ARIA2_ERRORS = {
    "3": "找不到文件（404）",
    "9": "磁盘空间不够",
    "19": "域名解析失败",
    "22": "服务器拒绝了请求（可能要登录）",
    "24": "服务器要求登录",
    "32": "校验不符：下载的文件和来源给的 md5 不一样",
}
_BAD_CHARS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


def partial_dir(base: Path, download_id: int) -> Path:
    return base / DOWNLOADS / PARTIAL / str(download_id)


def safe_name(name: str, download_id: int) -> str:
    """A file name safe on any storage: no separators or control characters, no leading
    dots, at most MAX_NAME_BYTES (the extension kept)."""
    name = _BAD_CHARS.sub("_", name).strip().lstrip(".").strip()
    if not name:
        return f"download-{download_id}"
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 10:
        stem, ext = name, ""
    suffix = f".{ext}" if ext else ""
    while len((stem + suffix).encode()) > MAX_NAME_BYTES:
        stem = stem[:-1]
    return (stem or f"download-{download_id}") + suffix


def _landing(base: Path, name: str) -> Path:
    """A free path in _下载 for `name`: name, name-2, name-3... ("(2)" would read as a
    preview of another file, see units.py)."""
    folder = base / DOWNLOADS
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    for n in range(1, 10_000):
        candidate = folder / (name if n == 1 else f"{stem}-{n}{'.' + ext if ext else ''}")
        if not candidate.exists():
            return candidate
    raise OSError(f"no free name for {name} in {folder}")


def find_twin(conn: sqlite3.Connection, root: str, base: Path, path: Path, rel: str) -> str | None:
    """The path of a file in the library identical to `path` (same size, same content)."""
    size = path.stat().st_size
    rows = conn.execute(
        "SELECT f.rel_path, f.mtime, h.hash, h.mtime AS hashed_mtime FROM files f "
        "LEFT JOIN file_hashes h ON h.file_id = f.id AND h.size = f.size "
        "WHERE f.root = ? AND f.size = ? AND f.rel_path != ? LIMIT ?",
        (root, size, rel, MAX_TWIN_CHECKS),
    ).fetchall()
    if not rows:
        return None
    mine = file_hash(path)[0]
    for row in rows:
        theirs = row["hash"] if row["hash"] and row["hashed_mtime"] == row["mtime"] else None
        if theirs is None:
            try:
                theirs = file_hash(base / row["rel_path"])[0]
            except OSError:
                continue
        if theirs == mine:
            return row["rel_path"]
    return None


def _error_text(status: dict) -> str:
    code = str(status.get("errorCode") or "")
    known = ARIA2_ERRORS.get(code)
    if known:
        return known
    message = status.get("errorMessage") or ""
    return f"下载失败（aria2 错误 {code}）{message}".strip()


def _clear(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def _is_web_page(path: Path) -> bool:
    """A page (a login form, a site's asset page) where a file was expected."""
    with path.open("rb") as f:
        head = f.read(HTML_SNIFF_BYTES).lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html"))


def _resumable(folder: Path) -> bool:
    """Whether aria2 can pick up what is in `folder`: every partial file still has its
    .aria2 control file. Without it aria2 would carry on from the file's length, but a
    download fetched in segments has holes below that length: a corrupt file."""
    if not folder.is_dir():
        return True
    names = {p.name for p in folder.iterdir()}
    return all(f"{name}.aria2" in names for name in names if not name.endswith(".aria2"))


def resolve_link(spec: str, title: str) -> tuple[str, str, dict]:
    """The link, file name and request headers of a download whose link is asked for
    at each start ("sketchfab:<uid>:<format>": its links expire; "polypizza:<id>:glb":
    its files want the key, which stays out of the queue). Raises SourceError,
    KeyError or ValueError."""
    site, _, rest = spec.partition(":")
    asset_id, _, fmt = rest.partition(":")
    if site == "sketchfab":
        from assetindex import ext_sketchfab  # imports this module

        return ext_sketchfab.resolve(asset_id, fmt, title)
    if site == "polypizza":
        from assetindex import ext_polypizza  # imports this module

        return ext_polypizza.resolve(asset_id, fmt, title)
    raise ValueError(f"不认识的下载方式：{site}")


LINK_REUSE_SECONDS = 120  # a link asked for lately serves again (Sketchfab's live ~300 s)
LINK_RETRY_SECONDS = 60  # the site unreachable or busy: ask again after this
MAX_RELINKS = 3  # a download whose link expired midway gets a fresh one this many times


class Fetcher:
    """One pass over the queue per tick(); the caller loops. `run_later(fn, *args)`
    runs the duplicate check (a thread by default; tests pass one that runs at once)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        settings: Settings,
        rpc: Aria2,
        mover_busy: Callable[[], bool] = lambda: False,
        free: Callable[[Path], int] = free_bytes,
        move: Callable[[str, str, bool], None] = move_no_replace,
        now: Callable[[], float] = time.time,
        run_later: Callable | None = None,
        resolve: Callable[[str, str], tuple[str, str, dict]] = resolve_link,
    ) -> None:
        self.conn, self.settings, self.rpc, self.resolve = conn, settings, rpc, resolve
        self._links: dict[int, tuple[float, tuple[str, str, dict]]] = {}  # download id: (when, (link, name, headers))
        self._link_waits: dict[int, float] = {}  # download id: when to ask its site again
        self._relinks: dict[int, int] = {}  # download id: fresh links it got after an error
        self.mover_busy, self.free, self.move, self.now = mover_busy, free, move, now
        self.run_later = run_later or ThreadPoolExecutor(max_workers=1, thread_name_prefix="twins").submit

    def tick(self) -> dict[int, dict]:
        """Start, follow, finish or stop downloads; returns the running ones' progress.
        Raises Aria2Unreachable while aria2 does not answer: nothing is failed for that."""
        self._stop_cancelled()
        progress = self._follow_active()
        self._start_queued()
        return progress

    def _base(self, root: str) -> Path | None:
        path = self.settings.roots.get(root)
        return path.resolve() if path is not None else None

    def _set(self, download_id: int, expect: tuple[str, ...], **fields) -> bool:
        """Change the row if it is still in one of the `expect`ed states."""
        names = ", ".join(f"{k} = ?" for k in fields)
        marks = ", ".join("?" for _ in expect)
        with self.conn:
            cur = self.conn.execute(
                f"UPDATE downloads SET {names} WHERE id = ? AND status IN ({marks})",
                (*fields.values(), download_id, *expect),
            )
        return cur.rowcount == 1

    def _forget(self, row) -> None:
        """Stop whatever aria2 runs for this download: its one file, or its parts."""
        if row["gid"] == BUNDLE_GID:
            for part in downloads.parts(self.conn, row["id"]):
                if part["gid"]:
                    self.rpc.forget(part["gid"])
            with self.conn:
                self.conn.execute("UPDATE download_parts SET gid = NULL WHERE download_id = ?", (row["id"],))
        elif row["gid"]:
            self.rpc.forget(row["gid"])

    def _fail(self, row, error: str, folder: Path | None = None) -> None:
        self._forget(row)
        if folder is not None:
            _clear(folder)
        self._set(row["id"], (row["status"],), status="failed", error=error, gid=None, finished=self.now())

    def _stop_cancelled(self) -> None:
        rows = self.conn.execute("SELECT id, root, gid FROM downloads WHERE status = 'cancelled' AND gid IS NOT NULL").fetchall()
        for row in rows:
            self._forget(row)
            base = self._base(row["root"])
            if base is not None:
                _clear(partial_dir(base, row["id"]))
            self._set(row["id"], ("cancelled",), gid=None)

    def _start_queued(self) -> None:
        rows = self.conn.execute("SELECT * FROM downloads WHERE status = 'queued' ORDER BY id").fetchall()
        for row in rows:
            base = self._base(row["root"])
            if base is None:
                self._fail(row, "没有这个根目录")
                continue
            if row["size"] and self.free(base) < row["size"] + FREE_MARGIN:
                self._fail(row, "存储空间不够放这个文件")
                continue
            parts = downloads.parts(self.conn, row["id"])
            if parts:
                self._hand_over_parts(row, base, parts)
            else:
                self._hand_over(row, base)

    def _hand_over_parts(self, row, base: Path, parts) -> bool:
        """Give aria2 every part not done nor running; False if the download failed or
        was cancelled meanwhile. A file a part left without its .aria2 control file is
        deleted first: aria2 would take it as complete."""
        folder = partial_dir(base, row["id"])
        if row["gid"] != BUNDLE_GID:  # marked first: a cancel or a failure then finds the parts started
            if not self._set(row["id"], (row["status"],), gid=BUNDLE_GID):
                return False
            row = {**dict(row), "gid": BUNDLE_GID}
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for part in parts:
                if part["done"] or (part["gid"] and self.rpc.status(part["gid"]) is not None):
                    continue
                target = folder / part["out"]
                if target.is_file() and not target.with_name(f"{target.name}.aria2").exists():
                    target.unlink()
                gid = self.rpc.add(part["url"], folder, USER_AGENT, part["md5"], out=part["out"])
                with self.conn:
                    self.conn.execute("UPDATE download_parts SET gid = ? WHERE download_id = ? AND idx = ?",
                                      (gid, row["id"], part["idx"]))
        except Aria2Unreachable:
            raise  # stays as it is, its started parts recorded: picked up once aria2 answers
        except (OSError, Aria2Error) as err:
            log.warning("download %s: a part was refused: %s", row["id"], err)
            self._fail(row, f"有一个文件下不了：{err}", folder)
            return False
        if not self._set(row["id"], (row["status"],), status="active"):  # cancelled meanwhile
            self._forget(row)
            _clear(folder)
            return False
        return True

    def _follow_parts(self, row, base: Path, parts) -> dict | None:
        """How far a download of several files got; finishes it once every part is done."""
        done = total = speed = 0
        lost = False
        for part in parts:
            size = part["size"] or 0
            status = None if part["done"] or not part["gid"] else self.rpc.status(part["gid"])
            if part["done"] or (status and status.get("status") == "complete"):
                if not part["done"]:
                    self.rpc.forget(part["gid"])
                    with self.conn:
                        self.conn.execute("UPDATE download_parts SET done = 1, gid = NULL WHERE download_id = ? AND idx = ?",
                                          (row["id"], part["idx"]))
                done, total = done + size, total + size
            elif status is None:  # aria2 restarted (or never got it)
                lost, total = True, total + size
            elif status.get("status") in ("error", "removed"):
                self._fail(row, f"{part['out']}：{_error_text(status)}", partial_dir(base, row["id"]))
                return None
            else:
                done += int(status.get("completedLength") or 0)
                total += int(status.get("totalLength") or 0) or size
                speed += int(status.get("downloadSpeed") or 0)
        if lost:
            log.info("download %s: parts unknown to aria2, handing them over again", row["id"])
            if not self._hand_over_parts(row, base, downloads.parts(self.conn, row["id"])):
                return None
        elif all(p["done"] for p in downloads.parts(self.conn, row["id"])):
            if not self.mover_busy():
                self._finish_parts(row, base)
            return None
        return {"done": done, "total": total, "speed": speed}

    def _finish_parts(self, row, base: Path) -> None:
        folder = partial_dir(base, row["id"])
        try:
            for control in folder.rglob("*.aria2"):
                control.unlink()
            target = _landing(base, safe_name(row["title"] or "", row["id"]))
            self.move(str(folder), str(target), True)
        except OSError as err:
            self._fail(row, f"下载完成，但放不进 {DOWNLOADS}：{err!r}", folder)
            return
        rel = target.relative_to(base).as_posix()
        self._set(row["id"], ("active", "cancelled"), status="done", path=rel, gid=None, finished=self.now())
        scan_request.request_scan(self.settings.data_dir)
        log.info("download %s landed at %s", row["id"], rel)

    def _hand_over(self, row, base: Path) -> None:
        folder = partial_dir(base, row["id"])
        if not _resumable(folder):
            log.warning("download %s lost its aria2 control file: starting it over", row["id"])
            _clear(folder)
        url, out, headers = row["url"], None, None
        if row["resolve"]:  # a link asked for at each start (resumes keep the file)
            link = self._link(row, folder)
            if link is None:
                return
            url, out, headers = link
        try:
            folder.mkdir(parents=True, exist_ok=True)
            gid = self.rpc.add(url, folder, USER_AGENT, row["md5"], out=out, headers=headers or None)
        except OSError as err:
            self._fail(row, f"建不了下载目录：{err!r}")
            return
        except Aria2Unreachable:
            raise  # the row stays as it is: tried again once aria2 answers
        except Aria2Error as err:
            log.warning("aria2 refused download %s: %s", row["id"], err)
            self._fail(row, f"aria2 不接受这个链接：{err}", folder)
            return
        try:
            recorded = self._set(row["id"], (row["status"],), status="active", gid=gid)
        except sqlite3.Error:  # e.g. locked: never leave aria2 a download no row knows
            self.rpc.forget(gid)
            raise
        if not recorded:  # cancelled meanwhile
            self.rpc.forget(gid)
            _clear(folder)

    def _link(self, row, folder: Path) -> tuple[str, str, dict] | None:
        """The download's link, file name and headers from its site; None meanwhile if the
        site is down (asked again in a while) or for good if it refuses (the download fails)."""
        now = self.now()
        cached = self._links.get(row["id"])
        if cached and now - cached[0] < LINK_REUSE_SECONDS:
            return cached[1]
        if self._link_waits.get(row["id"], 0) > now:
            return None
        try:
            link = self.resolve(row["resolve"], row["title"] or f"download-{row['id']}")
        except Exception as err:  # the site's answer, whatever it is
            if getattr(err, "transient", False):
                log.info("download %s: its site is down, asking again later: %s", row["id"], err)
                self._link_waits[row["id"]] = now + LINK_RETRY_SECONDS
                return None
            log.warning("download %s: no link from the site: %r", row["id"], err)
            self._fail(row, f"网站没给下载链接：{err}", folder)
            return None
        self._links[row["id"]] = (now, link)
        return link

    def _follow_active(self) -> dict[int, dict]:
        progress = {}
        rows = self.conn.execute("SELECT * FROM downloads WHERE status = 'active' ORDER BY id").fetchall()
        for row in rows:
            base = self._base(row["root"])
            if base is None:
                self._fail(row, "没有这个根目录")
                continue
            parts = downloads.parts(self.conn, row["id"])
            if parts:
                running = self._follow_parts(row, base, parts)
                if running:
                    progress[row["id"]] = running
                continue
            status = self.rpc.status(row["gid"]) if row["gid"] else None
            if status is None:  # aria2 restarted: it resumes into the same folder
                log.info("download %s unknown to aria2: handing it over again", row["id"])
                self._hand_over(row, base)
                continue
            state = status.get("status")
            if state == "complete":
                if not self.mover_busy():  # never add files while a move job rearranges the root
                    self._finish(row, base)
            elif state == "error" and row["resolve"] and self._relinks.get(row["id"], 0) < MAX_RELINKS:
                # its link may have expired midway (a slow download, a dropped connection): a fresh one, resumed
                log.info("download %s failed (%s): asking for a fresh link", row["id"], _error_text(status))
                self._relinks[row["id"]] = self._relinks.get(row["id"], 0) + 1
                self._links.pop(row["id"], None)
                self.rpc.forget(row["gid"])
                self._hand_over(row, base)
            elif state in ("error", "removed"):
                self._fail(row, _error_text(status), partial_dir(base, row["id"]))
            else:
                total, done = int(status.get("totalLength") or 0), int(status.get("completedLength") or 0)
                if total and not row["size"] and not self._room_for(row, base, total, done):
                    continue
                progress[row["id"]] = {"done": done, "total": total, "speed": int(status.get("downloadSpeed") or 0)}
        return progress

    def _room_for(self, row, base: Path, total: int, done: int) -> bool:
        """The size just became known (aria2 got the response): is there room for the rest?"""
        self._set(row["id"], ("active",), size=total)
        if self.free(base) < total - done + FREE_MARGIN:
            self._fail(row, "存储空间不够放这个文件", partial_dir(base, row["id"]))
            return False
        return True

    def _finish(self, row, base: Path) -> None:
        folder = partial_dir(base, row["id"])
        files = [p for p in folder.iterdir() if p.is_file() and not p.name.endswith(".aria2")] if folder.is_dir() else []
        if len(files) != 1:
            self._fail(row, f"下载完成，但下载目录里有 {len(files)} 个文件", folder)
            return
        try:
            if _is_web_page(files[0]):
                self._fail(row, "下到的是一个网页，不是文件：要贴文件本身的下载直链（网页上下载按钮的链接）", folder)
                return
            target = _landing(base, safe_name(files[0].name, row["id"]))
            self.move(str(files[0]), str(target), False)
        except OSError as err:
            self._fail(row, f"下载完成，但放不进 {DOWNLOADS}：{err!r}", folder)
            return
        # Landed: recorded at once, so nothing after this can make it download again.
        rel = target.relative_to(base).as_posix()
        self._set(row["id"], ("active", "cancelled"), status="done", path=rel, gid=None, finished=self.now())
        self.rpc.forget(row["gid"])
        _clear(folder)
        scan_request.request_scan(self.settings.data_dir)
        log.info("download %s landed at %s", row["id"], rel)
        self.run_later(self._mark_twin, row["id"], row["root"], rel)

    def _mark_twin(self, download_id: int, root: str, rel: str) -> None:
        mark_twin(self.settings, download_id, root, rel)


def mark_twin(settings: Settings, download_id: int, root: str, rel: str) -> None:
    """A duplicate check on its own connection (it runs on another thread)."""
    base = settings.roots[root].resolve()
    conn = connect(settings.db_path, init_schema=False)
    try:
        twin = find_twin(conn, root, base, base / rel, rel)
        if twin:
            with conn:
                conn.execute("UPDATE downloads SET status = 'duplicate', dup_of = ? WHERE id = ? AND status = 'done'",
                             (twin, download_id))
            log.info("download %s is the same as %s", download_id, twin)
    except Exception:
        log.exception("duplicate check of download %s failed", download_id)
    finally:
        conn.close()
