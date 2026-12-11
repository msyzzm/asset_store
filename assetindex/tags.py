"""Pack tags for search (2026-11-17): the view a pack suits (top-down, side-on...), its
art style and themes, asked of the vision model with the same facts and picture the
organizer uses. Kept in their own table, apart from the organizer's decisions; search by
pack shows them. The view is a hint, never a filter: a 3D scene often suits any view.

Runs in the captioner (the model's one user at a time), started from the web with the
packs to tag: tried on a few first, then on all.
"""

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Annotated, Protocol

from fastapi import Body, Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from assetindex import caption_job, classify
from assetindex.caption import load_config
from assetindex.classify import STYLES, TAG_RULES, VIEWS, theme_words  # noqa: F401 (VIEWS, STYLES re-exported)
from assetindex.config import Settings
from assetindex.caption_job import LOCK_NAME  # the model's lock, which organizing holds too
from assetindex.embedding import EmbedError
from assetindex.scan_request import write_json_atomic
from assetindex.scanlock import is_scan_running

log = logging.getLogger(__name__)

ANSWER_TOKENS = 1500  # 200 was cut short when "auto" landed on a model that reasons first
ANSWER_SHOWN = 80  # chars of an answer without JSON kept in its error: why it went wrong
MAX_PATHS = 5000
MAX_ERROR_CHARS = 300
REQUEST_NAME = "tags.request"
STATUS_NAME = "tags.status"
STOP_NAME = "tags.stop"


@dataclass(frozen=True)
class Tags:
    view: str
    style: str
    themes: tuple[str, ...]


@dataclass(frozen=True)
class TagStatus:
    running: bool = False
    root: str | None = None
    total: int = 0
    done: int = 0
    failed: int = 0
    current: str | None = None
    stopped: bool = False
    error: str | None = None
    last_error: str | None = None  # the latest pack that failed, and why
    started: float | None = None
    finished: float | None = None


class Asker(Protocol):
    def ask(self, prompt: str, jpeg: bytes | None, max_tokens: int) -> str: ...


def build_prompt(facts: str) -> str:
    return (
        "你在给一个游戏美术素材库打标签。下面是一个素材包的信息，附图是包里几张图拼成的预览（可能没有）。\n"
        f"{TAG_RULES}\n"
        '只输出一个 JSON，不要别的文字：{"view": "视角", "style": "画风", "themes": "题材"}\n\n'
        f"素材包信息：\n{facts}\n\n"
        "再说一次：直接回答，只输出那一个 JSON。"
    )


def parse_tags(text: str) -> Tags:
    """The model's JSON answer, checked; ValueError if there is none. The last flat {...}
    that parses: a model that thinks aloud first may quote the format on its way."""
    if not classify.FLAT_OBJECT.search(text):
        said = " ".join(text.split())[:ANSWER_SHOWN] or "（空）"
        raise ValueError(f"回答里没有 JSON：{said}")
    data = classify.last_json_object(text)
    if not isinstance(data, dict):
        raise ValueError("回答不是 JSON 对象")
    view, style, themes = data.get("view"), data.get("style"), data.get("themes")
    return Tags(
        view=view if view in VIEWS else "不限",
        style=style if style in STYLES else "其他",
        themes=theme_words(themes),
    )


def save_tags(conn: sqlite3.Connection, root: str, path: str, tags: Tags, model: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO pack_tags (root, path, view, style, themes, model, created) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (root, path) DO UPDATE SET view = excluded.view, style = excluded.style,"
            " themes = excluded.themes, model = excluded.model, created = excluded.created",
            (root, path, tags.view, tags.style, "、".join(tags.themes), model, time.time()),
        )


def tags_of(conn: sqlite3.Connection, root: str, path: str) -> dict | None:
    row = conn.execute("SELECT view, style, themes FROM pack_tags WHERE root = ? AND path = ?", (root, path)).fetchone()
    if row is None:
        return None
    return {"view": row[0], "style": row[1], "themes": [t for t in (row[2] or "").split("、") if t]}


def _is_dir(conn: sqlite3.Connection, root: str, path: str) -> bool | None:
    """True for a folder pack, False for a file pack, None if `path` is no pack: the
    organizer's units decide (with the user's splits and joins); a pack it has not seen
    yet is told by the index, as long as it is a file or a folder of files."""
    row = conn.execute("SELECT is_dir FROM organize_units WHERE root = ? AND path = ?", (root, path)).fetchone()
    if row is not None:
        return bool(row[0])
    if conn.execute("SELECT 1 FROM organize_units WHERE root = ? AND path LIKE ? || '/%' LIMIT 1",
                    (root, path)).fetchone():
        return None  # a folder holding packs, not a pack
    if conn.execute("SELECT 1 FROM files WHERE root = ? AND rel_path = ?", (root, path)).fetchone():
        return False
    low, high = classify.under(path)
    found = conn.execute(
        "SELECT 1 FROM files WHERE root = ? AND rel_path >= ? AND rel_path < ? LIMIT 1", (root, low, high)
    ).fetchone()
    return True if found else None


def _tag_one(conn: sqlite3.Connection, settings: Settings, root: str, path: str, client: Asker, model: str) -> None:
    """Raises ValueError (this pack) or EmbedError (the model)."""
    is_dir = _is_dir(conn, root, path)
    if is_dir is None:
        raise ValueError("索引里没有这个包（可能已移走，等扫描更新）")
    prompt = build_prompt(classify.digest(conn, root, path, is_dir))
    jpeg = classify.picture(conn, settings, root, path, is_dir)
    save_tags(conn, root, path, parse_tags(client.ask(prompt, jpeg, ANSWER_TOKENS)), model)


@dataclass(frozen=True)
class Patience:
    """As the organizer (caption settings): API errors on one pack are retried after a wait;
    so many failures in a row, of any kind, stop the job."""
    retries: int = 3
    retry_wait: float = 10
    max_failures: int = 100


def _attempt(conn, settings, root, path, client, model, patience: Patience, sleep) -> None:
    """One pack, its API errors retried. Raises what finally failed."""
    for attempt in range(patience.retries + 1):
        try:
            _tag_one(conn, settings, root, path, client, model)
            return
        except EmbedError as err:
            if err.item_problem or attempt == patience.retries:
                raise
            log.warning("model API error on %r (try %d): %s", path, attempt + 1, err)
            sleep(patience.retry_wait)


def run_tags(
    conn: sqlite3.Connection, settings: Settings, root: str, paths: list[str], client: Asker, model: str,
    should_stop: Callable[[], bool] = lambda: False, report: Callable[[TagStatus], None] = lambda status: None,
    patience: Patience = Patience(), sleep: Callable[[float], None] = time.sleep,
) -> TagStatus:
    """Tag the packs one by one. A pack that fails (a bad answer, API errors on every try,
    anything odd about it) fails alone; `patience.max_failures` in a row stop the job, and
    the tags so far are kept."""
    status = TagStatus(running=True, root=root, total=len(paths), started=time.time())
    in_a_row = 0
    for path in paths:
        if should_stop():
            status = replace(status, stopped=True)
            break
        report(replace(status, current=path))
        try:
            _attempt(conn, settings, root, path, client, model, patience, sleep)
            status, in_a_row = replace(status, done=status.done + 1), 0
        except Exception as err:  # this pack only: a broken one must not end a nine-hour job
            log.warning("tags for %r: %r", path, err)
            in_a_row += 1
            status = replace(status, failed=status.failed + 1, last_error=f"{path}：{err}"[:MAX_ERROR_CHARS])
            if in_a_row >= patience.max_failures:
                status = replace(status, error=f"连续 {in_a_row} 个都失败，已停止：{err}"[:MAX_ERROR_CHARS])
                break
    return replace(status, running=False, current=None, finished=time.time())


# ---- request / stop / status files ---------------------------------------------------


def request_job(data_dir: Path, root: str, paths: list[str]) -> None:
    _request(data_dir, {"root": root, "paths": paths})


def request_untagged(data_dir: Path, scope: caption_job.Scope) -> None:
    """Every analysed pack under the scope without tags; the captioner lists them."""
    _request(data_dir, {"root": scope.root, "prefix": scope.prefix, "untagged": True})


def _request(data_dir: Path, job: dict) -> None:
    (data_dir / STOP_NAME).unlink(missing_ok=True)
    write_json_atomic(data_dir / REQUEST_NAME, job)


def take_job(data_dir: Path) -> dict | None:
    path = data_dir / REQUEST_NAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raw = None
    path.unlink(missing_ok=True)
    return raw if isinstance(raw, dict) else None


def is_requested(data_dir: Path) -> bool:
    return (data_dir / REQUEST_NAME).exists()


def stop_requested(data_dir: Path) -> bool:
    return (data_dir / STOP_NAME).exists()


def write_status(data_dir: Path, status: TagStatus) -> None:
    write_json_atomic(data_dir / STATUS_NAME, asdict(status))


def read_status(data_dir: Path) -> dict:
    """The job's status; "running" left by a captioner that was killed says so."""
    base = asdict(TagStatus())
    try:
        raw = json.loads((data_dir / STATUS_NAME).read_text(encoding="utf-8"))
        base.update({k: v for k, v in raw.items() if k in base} if isinstance(raw, dict) else {})
    except (OSError, ValueError):
        pass
    if base["running"] and not is_scan_running(data_dir, LOCK_NAME):
        base.update(running=False, error=base["error"] or "中途断了（captioner 被停止或重启），可以重新开始")
    return {**base, "requested": is_requested(data_dir)}


class TagRequest(BaseModel):
    """Given packs (paths), or with no paths every analysed pack under `prefix` still without tags."""

    root: str
    paths: list[Annotated[str, Field(min_length=1, max_length=1000)]] | None = Field(None, min_length=1, max_length=MAX_PATHS)
    prefix: str = Field("", max_length=1000)


def add_tag_routes(app: FastAPI, settings: Settings, page_request: Callable) -> None:
    @app.get("/api/organize/tags")
    def api_tag_status() -> dict:
        return read_status(settings.data_dir)

    @app.post("/api/organize/tags", status_code=202, dependencies=[Depends(page_request)])
    def api_tag(body: Annotated[TagRequest, Body()]) -> dict:
        if body.root not in settings.roots:
            raise HTTPException(422, "没有这个根目录")
        if body.paths is not None and any(p.startswith("/") or ".." in p.split("/") for p in body.paths):
            raise HTTPException(422, "路径要是根目录下的相对路径")
        if not load_config(settings.data_dir).active:
            raise HTTPException(409, "打标签要用看图模型：先在「设置 › 看图模型」里设置好接口")
        status = read_status(settings.data_dir)
        if status["running"] or status["requested"]:
            raise HTTPException(409, "已经有一个打标签任务在跑")
        if body.paths is not None:
            request_job(settings.data_dir, body.root, body.paths)
        else:
            try:
                scope = caption_job.parse_scope({"root": body.root, "prefix": body.prefix}, settings.roots)
            except ValueError as err:
                raise HTTPException(422, str(err)) from None
            request_untagged(settings.data_dir, scope)
        return read_status(settings.data_dir)

    @app.post("/api/organize/tags/stop", dependencies=[Depends(page_request)])
    def api_tag_stop() -> dict:
        (settings.data_dir / REQUEST_NAME).unlink(missing_ok=True)
        (settings.data_dir / STOP_NAME).touch()
        return read_status(settings.data_dir)
