"""Covers for archive packs that came with none: no picture beside them and none inside
(no Preview.png or Cover.jpg, no DAZ store picture in Runtime/Support). A third-party
DAZ product is one: its store picture lives on the shop's page, not in the archive.

`uncovered` lists them; `save_cover` writes a picture sent for one beside the archive,
under the archive's own name, where a downloaded pack's cover sits: the organizer pairs
the two, and the picture is the pack's cover from then on. It never replaces a file.
"""

import io
import os
import sqlite3
import uuid
from pathlib import Path

from PIL import Image

from assetindex.archive_previews import named_cover, support_covers
from assetindex.categories import DOWNLOADS, DUPLICATES, PARTIAL, TO_DELETE
from assetindex.kinds import LISTABLE_ARCHIVE_EXTS, THUMBNAIL_EXTS
from assetindex.organize_apply import move_no_replace
from assetindex.packs import _cached_layout, _Request
from assetindex.scanner import FileEntry, _upsert
from assetindex.unpack import _free_name
from assetindex.units import ANY_PRODUCT_ID

MAX_COVER_BYTES = 10 << 20
MAX_COVER_PIXELS = 40_000_000
FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
ASIDE = (TO_DELETE + "/", DUPLICATES + "/", DOWNLOADS + "/" + PARTIAL + "/")


class Refused(Exception):
    """The cover cannot be saved for this pack (HTTP 409)."""


def _has_inside_cover(conn: sqlite3.Connection, file_id: int) -> bool:
    entries = [tuple(r) for r in conn.execute("SELECT id, path, size FROM archive_entries WHERE file_id = ?", (file_id,))]
    return named_cover(entries) is not None or bool(support_covers(entries))


def _has_picture_beside(conn: sqlite3.Connection, root: str, rel_path: str) -> bool:
    req = _Request(conn)
    layout = req.layout(root)
    return any(
        r["ext"] in THUMBNAIL_EXTS and layout.unit_of(r["rel_path"]) == (rel_path, False)
        for r in req.in_folder(root, rel_path.rpartition("/")[0])
    )


def uncovered(conn: sqlite3.Connection, root: str, engine: str = "") -> list[dict]:
    """Archive packs with no cover of their own, by path; only `engine`'s if given."""
    layout = _cached_layout(conn, root)
    archives: dict[str, int] = {}
    pictured: set[str] = set()
    rows = conn.execute(
        "SELECT f.id, f.rel_path, f.ext, a.engine, a.status FROM files f"
        " LEFT JOIN archives a ON a.file_id = f.id WHERE f.root = ?",
        (root,),
    )
    for file_id, rel_path, ext, file_engine, status in rows:
        path, is_dir = layout.unit_of(rel_path)
        if is_dir or path.startswith(ASIDE):
            continue
        if ext in THUMBNAIL_EXTS:
            pictured.add(path)
        elif (rel_path == path and ext in LISTABLE_ARCHIVE_EXTS and status == "ok"
              and (not engine or file_engine == engine)):
            archives[path] = file_id
    return [
        {"id": file_id, "path": path}
        for path, file_id in sorted(archives.items())
        if path not in pictured and not _has_inside_cover(conn, file_id)
    ]


def picture_ext(data: bytes) -> str:
    """The extension the picture is saved with; ValueError if it is no picture we take."""
    if len(data) > MAX_COVER_BYTES:
        raise ValueError(f"图片太大：最多 {MAX_COVER_BYTES >> 20} MB")
    try:
        with Image.open(io.BytesIO(data), formats=list(FORMATS)) as im:
            if im.width * im.height > MAX_COVER_PIXELS:
                raise ValueError(f"图片像素太多：{im.width}x{im.height}")
            im.verify()
            return FORMATS[im.format]
    except ValueError:
        raise
    except Exception as err:  # Pillow raises many types on malformed files
        raise ValueError(f"不是 JPEG、PNG 或 WebP 图片：{err}") from None


def save_cover(conn: sqlite3.Connection, root: str, base: Path, rel_path: str, data: bytes) -> str:
    """Write `data` beside the archive at `rel_path` as its cover; the cover's path."""
    row = conn.execute(
        "SELECT f.id, f.ext, f.scan_id FROM files f JOIN archives a ON a.file_id = f.id"
        " WHERE f.root = ? AND f.rel_path = ?",
        (root, rel_path),
    ).fetchone()
    if row is None or row["ext"] not in LISTABLE_ARCHIVE_EXTS:
        raise LookupError("没有这个压缩包")
    if rel_path.startswith(ASIDE):
        raise Refused("这个压缩包已经放到一边了")
    if _has_picture_beside(conn, root, rel_path) or _has_inside_cover(conn, row["id"]):
        raise Refused("这个包已经有封面了")
    ext = picture_ext(data)
    base = base.resolve()
    name = rel_path.rpartition("/")[2]
    target = (base / rel_path).with_name(f"{name.rpartition('.')[0]}.{ext}")
    if not target.resolve().parent.is_relative_to(base):
        raise LookupError("没有这个压缩包")
    if not os.access(target.parent, os.W_OK):
        raise Refused("资产库是只读挂载：封面写不进去（.env 里 ASSET_MOVER_ACCESS=rw）")
    staging = base / DOWNLOADS / PARTIAL / f"cover-{uuid.uuid4().hex}"
    staging.mkdir(parents=True)
    tmp = staging / target.name
    try:
        tmp.write_bytes(data)
        try:
            move_no_replace(str(tmp), str(target), False)
        except FileExistsError:
            raise Refused(f"{target.name} 已经存在") from None
    finally:
        tmp.unlink(missing_ok=True)
        staging.rmdir()
    cover = target.relative_to(base).as_posix()
    stat = target.stat()
    with conn:  # indexed now, so the pack shows it before the next scan
        _upsert(conn, root, row["scan_id"], [FileEntry(cover, stat.st_size, stat.st_mtime)])
    return cover


def take_back(conn: sqlite3.Connection, root: str, base: Path, rel_path: str) -> str:
    """Move the cover `save_cover` would write for the archive at `rel_path` (the picture
    of the archive's own name beside it) into _待删除; where it went. A wrong cover sent
    is taken back this way; the user empties _待删除 as with anything else."""
    stem = rel_path.rpartition(".")[0]
    rows = conn.execute(
        "SELECT id, rel_path, ext, kind FROM files WHERE root = ? AND rel_path >= ? AND rel_path < ?",
        (root, stem + ".", stem + "/"),  # "." < "/": stem.<anything> without deeper paths
    ).fetchall()
    pictures = [r for r in rows if r["ext"] in THUMBNAIL_EXTS and r["rel_path"] == f"{stem}.{r['ext']}"]
    if rel_path.startswith(ASIDE) or not any(r["rel_path"] == rel_path for r in rows) or len(pictures) != 1:
        raise LookupError("这个压缩包旁边没有同名封面")
    picture = pictures[0]
    base = base.resolve()
    source = base / picture["rel_path"]
    if not source.resolve().is_relative_to(base):
        raise LookupError("这个压缩包旁边没有同名封面")
    trash = base / TO_DELETE
    trash.mkdir(exist_ok=True)
    target = _free_name(trash, source.name)
    try:
        move_no_replace(str(source), str(target), False)
    except FileExistsError:
        raise Refused(f"{target.name} 已经存在") from None
    moved = target.relative_to(base).as_posix()
    with conn:
        conn.execute("UPDATE files SET rel_path = ?, name = ? WHERE id = ?", (moved, target.name, picture["id"]))
    return moved


def set_product_id(conn: sqlite3.Connection, root: str, rel_path: str, product_id: str) -> str:
    """Note the shop's product id of the pack at `rel_path` (its archive or folder), so it
    is found by it; the id as stored. A pack renamed before ids were kept gets it back."""
    product_id = product_id.strip()
    if not ANY_PRODUCT_ID.fullmatch(product_id):
        raise ValueError(f"不像产品编号：{product_id!r}（如 RH24032201、RT58588、IM00019009-01、DAZ_3D_84628）")
    rows = conn.execute(
        "SELECT id FROM files WHERE root = ? AND rel_path = ?", (root, rel_path)
    ).fetchall()
    if not rows:
        raise LookupError("没有这个包")
    with conn:
        conn.execute("UPDATE files SET product_id = ? WHERE id = ?", (product_id, rows[0]["id"]))
    return product_id
