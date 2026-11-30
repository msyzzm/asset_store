"""Search by pack, for agents: every matching file is counted for the pack it belongs to
(a folder, or an archive with its previews, as the organizer splits a root), and a pack
is one result however many of its files match: an unpacked pack's hundreds of .uasset
files no longer push every other pack off the page.

Order: packs whose own name holds every word, then packs matched by files inside (most
hits first), then packs only the meaning matched (semantic search, in its order). Packs
set aside (_待删除, _Duplicates) are never offered.
"""

import sqlite3
import threading
from dataclasses import dataclass, field

from assetindex import pack_grid
from assetindex.archive_previews import cover_version, folder_cover
from assetindex.archive_queries import entry_hits
from assetindex.categories import DUPLICATES, TO_DELETE
from assetindex.classify import under
from assetindex.fab_covers import cover_url as fab_cover_url
from assetindex.kinds import LISTABLE_ARCHIVE_EXTS, THUMBNAIL_EXTS
from assetindex.search import _where_with_terms, parse_terms
from assetindex.tags import STYLES, VIEWS, tags_of
from assetindex.units import Layout, stored_layout

MAX_HITS = 5  # files shown per pack: enough to see why it matched
MAX_PACKS = 50
MAX_CAPTION_IDS = 500
LONE_MAX_FILES = 12  # a folder of more is a folder, whatever it holds
LONE_EXTRAS = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp", "url", "txt", "html", "htm", "lnk", "pdf"})
ASIDE = (TO_DELETE + "/", DUPLICATES + "/")
DIMS = (("01_2D/", "2D"), ("02_3D/", "3D"), ("03_Audio/", "audio"))
UNREAL_EXTS = ("uasset", "umap")
UNITY_EXTS = ("unitypackage", "unity", "prefab")
DAZ_EXTS = ("duf", "dsf", "dsa", "dse", "dsx")
# A pack's cover, best first: a picture in it (or an archive's contact sheet); for a UE
# pack, its Fab listing's picture; a file the server draws (DRAWN_EXTS); a grid of the
# editor thumbnails its .uasset carry; one such thumbnail.
DRAWN_EXTS = ("svg", "hdr", "exr", "obj", "fbx", "glb", "gltf")
# What decides how a root splits into packs: its files, and the user's splits, joins and
# decided folder packs (see units.stored_layout).
LAYOUT_KEY = """
SELECT (SELECT COUNT(*) || ':' || IFNULL(MAX(id), 0) || ':' || IFNULL(SUM(mtime), 0) FROM files WHERE root = ?1),
       (SELECT COUNT(*) || ':' || IFNULL(MAX(rowid), 0) FROM unit_splits WHERE root = ?1),
       (SELECT COUNT(*) || ':' || IFNULL(MAX(rowid), 0) FROM unit_joins WHERE root = ?1),
       (SELECT COUNT(*) || ':' || IFNULL(MAX(updated), 0) FROM organize_units
        WHERE root = ?1 AND is_dir = 1 AND status IN ('accepted', 'rejected'))
"""

_layouts: dict[str, tuple[tuple, Layout]] = {}
_layouts_lock = threading.Lock()


@dataclass(frozen=True)
class PackResult:
    total: int
    packs: list[dict]


@dataclass
class _Found:
    root: str
    path: str
    is_dir: bool
    match: str  # "name" | "inside" | "meaning"; "all" when browsing with no words
    hits: list[str]


@dataclass
class _Request:
    """One search: each root's layout looked up once, each folder's files read once."""

    conn: sqlite3.Connection
    terms: list[str] = field(default_factory=list)
    layouts: dict[str, Layout] = field(default_factory=dict)
    folders: dict[tuple[str, str], list[sqlite3.Row]] = field(default_factory=dict)

    def layout(self, root: str) -> Layout:
        if root not in self.layouts:
            self.layouts[root] = _cached_layout(self.conn, root)
        return self.layouts[root]

    def in_folder(self, root: str, folder: str) -> list[sqlite3.Row]:
        """Files in `folder` and one level down (where a preview folder sits), not deeper:
        a category folder also holds unpacked packs of thousands of files."""
        if (root, folder) not in self.folders:
            low, high = under(folder) if folder else ("", "\U0010ffff")
            self.folders[(root, folder)] = self.conn.execute(
                "SELECT f.id, f.rel_path, f.ext, f.size, a.engine, a.preview_state FROM files f"
                " LEFT JOIN archives a ON a.file_id = f.id WHERE f.root = ? AND f.rel_path >= ? AND f.rel_path < ?"
                " AND length(substr(f.rel_path, ?)) - length(replace(substr(f.rel_path, ?), '/', '')) <= 1",
                (root, low, high, len(low) + 1, len(low) + 1),
            ).fetchall()
        return self.folders[(root, folder)]


def _cached_layout(conn: sqlite3.Connection, root: str) -> Layout:
    """The root's packs, recomputed only when what decides them changed."""
    key = tuple(conn.execute(LAYOUT_KEY, (root,)).fetchone())
    with _layouts_lock:
        cached = _layouts.get(root)
        if cached and cached[0] == key:
            return cached[1]
    shape = stored_layout(conn, root)[1]
    with _layouts_lock:
        _layouts[root] = (key, shape)
    return shape


def _newest(req: _Request) -> dict[tuple[str, str], int]:
    """Each pack's newest file id: a new row's id is above every row present, so the pack
    that came in last has the largest (a move keeps a file's id)."""
    newest: dict[tuple[str, str], int] = {}
    for root, rel_path, file_id in req.conn.execute("SELECT root, rel_path, id FROM files"):
        key = (root, req.layout(root).unit_of(rel_path)[0])
        if file_id > newest.get(key, 0):
            newest[key] = file_id
    return newest


def pictureless_unreal(conn: sqlite3.Connection, root: str) -> list[str]:
    """Paths of the UE packs with no picture or contact sheet in them, in one pass: the
    ones a Fab cover is looked for."""
    layout = _cached_layout(conn, root)
    found: dict[str, list[bool]] = {}  # path -> [has a picture, is Unreal]
    rows = conn.execute(
        "SELECT f.rel_path, f.ext, a.preview_state, a.engine FROM files f"
        " LEFT JOIN archives a ON a.file_id = f.id WHERE f.root = ?",
        (root,),
    )
    for rel_path, ext, preview_state, engine in rows:
        path = layout.unit_of(rel_path)[0]
        if path.startswith(ASIDE):
            continue
        seen = found.setdefault(path, [False, False])
        seen[0] = seen[0] or ext in THUMBNAIL_EXTS or (ext in LISTABLE_ARCHIVE_EXTS and preview_state == 1)
        seen[1] = seen[1] or ext in UNREAL_EXTS or engine == "unreal"
    return sorted(path for path, (picture, unreal) in found.items() if unreal and not picture)


def _in_category(path: str, category: str) -> bool:
    parent = path.rpartition("/")[0]
    return not category or parent == category or parent.startswith(category + "/")


def _own_name(path: str, is_dir: bool) -> str:
    name = path.rpartition("/")[2]
    return (name if is_dir else name.rpartition(".")[0] or name).lower()


def _group(req: _Request, rows, terms: list[str], category: str) -> dict[tuple[str, str], _Found]:
    found: dict[tuple[str, str], _Found] = {}
    for root, rel_path in rows:
        path, is_dir = req.layout(root).unit_of(rel_path)
        if path.startswith(ASIDE) or not _in_category(path, category):
            continue
        pack = found.get((root, path))
        if pack is None:
            own = bool(terms) and all(t.lower() in _own_name(path, is_dir) for t in terms)
            pack = found[(root, path)] = _Found(root, path, is_dir, "name" if own else "inside", [])
        pack.hits.append(rel_path[len(path) + 1 :] if is_dir else rel_path.rpartition("/")[2])
    return found


def _ranked(word: dict, meaning: dict) -> list[_Found]:
    """Named packs first (most hits first); then the rest by meaning, whether a word
    matched inside or not; last, packs only a word inside matched (most hits first). A
    pack with one file called "fighter" no longer outranks every warrior pack."""
    closeness = {key: n for n, key in enumerate(meaning)}  # in the order semantic search gave
    named = [p for p in word.values() if p.match == "name"]
    rest = [p for p in word.values() if p.match != "name"]
    for key, pack in meaning.items():
        if key not in word:
            pack.match = "meaning"
            rest.append(pack)
    unranked = len(closeness)

    def order(pack: _Found) -> tuple:
        return closeness.get((pack.root, pack.path), unranked), -len(pack.hits), pack.path

    return sorted(named, key=lambda p: (-len(p.hits), p.path)) + sorted(rest, key=order)


def _every_pack(req: _Request, category: str) -> list[_Found]:
    """No words: every pack, by path (category, then name), for browsing."""
    rows = req.conn.execute("SELECT root, rel_path FROM files").fetchall()
    found = _group(req, rows, [], category)
    for pack in found.values():
        pack.match, pack.hits = "all", []
    return sorted(found.values(), key=lambda p: (p.root, p.path.casefold(), p.path))  # "nikke" beside "Nier"


def _folder_pack(req: _Request, pack: _Found) -> tuple[int, int, int | None, int | None, str | None, list[int]]:
    """(files, bytes, a picture's id, a drawn file's id, engine, a few ids for a caption)
    of a folder pack."""
    conn, (low, high) = req.conn, under(pack.path)
    files, size = conn.execute(
        "SELECT COUNT(*), IFNULL(SUM(size), 0) FROM files WHERE root = ? AND rel_path >= ? AND rel_path < ?",
        (pack.root, low, high),
    ).fetchone()
    picture, drawn = (
        conn.execute(
            f"SELECT id FROM files WHERE root = ? AND rel_path >= ? AND rel_path < ? AND ext IN ({','.join('?' * len(exts))})"
            " ORDER BY rel_path LIMIT 1",
            (pack.root, low, high, *exts),
        ).fetchone()
        for exts in (sorted(THUMBNAIL_EXTS), DRAWN_EXTS)
    )
    # The folder's own Preview.png or Cover.jpg first; no picture: an archive's contact
    # sheet is one (a folder of several archives, too).
    named = folder_cover(conn, pack.root, pack.path)
    picture = (named,) if named is not None else picture or conn.execute(
        "SELECT f.id FROM files f JOIN archives a ON a.file_id = f.id"
        " WHERE f.root = ? AND f.rel_path >= ? AND f.rel_path < ? AND a.preview_state = 1 ORDER BY f.rel_path LIMIT 1",
        (pack.root, low, high),
    ).fetchone()
    engine = conn.execute(
        "SELECT a.engine FROM files f JOIN archives a ON a.file_id = f.id"
        " WHERE f.root = ? AND f.rel_path >= ? AND f.rel_path < ? AND a.engine IS NOT NULL LIMIT 1",
        (pack.root, low, high),
    ).fetchone()
    found_ext = [r[0] for r in conn.execute(
        f"SELECT DISTINCT ext FROM files WHERE root = ? AND rel_path >= ? AND rel_path < ?"
        f" AND ext IN ({','.join('?' * (len(UNREAL_EXTS) + len(UNITY_EXTS)))}) LIMIT 2",
        (pack.root, low, high, *UNREAL_EXTS, *UNITY_EXTS),
    )]
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM files WHERE root = ? AND rel_path >= ? AND rel_path < ? ORDER BY rel_path LIMIT ?",
        (pack.root, low, high, MAX_CAPTION_IDS),
    )]
    first = lambda row: row[0] if row else None  # noqa: E731
    return files, size, first(picture), first(drawn), engine[0] if engine else _engine_of(found_ext), ids


def _lone_archive(req: _Request, pack: _Found, files: int) -> sqlite3.Row | None:
    """The one archive a folder pack holds when the rest is pictures, readmes or links (588
    live folders, 2026-11-17: a UE pack's .rar in a folder of its name); else None."""
    if files > LONE_MAX_FILES:
        return None
    low, high = under(pack.path)
    rows = req.conn.execute(
        "SELECT f.id, f.rel_path, f.ext, a.preview_state FROM files f LEFT JOIN archives a ON a.file_id = f.id"
        " WHERE f.root = ? AND f.rel_path >= ? AND f.rel_path < ?",
        (pack.root, low, high),
    ).fetchall()
    archives = [r for r in rows if r["ext"] in LISTABLE_ARCHIVE_EXTS]
    if len(archives) != 1 or any(r["ext"] not in LONE_EXTRAS for r in rows if r not in archives):
        return None
    return archives[0]


def _engine_of(exts) -> str | None:
    exts = {(e or "").lower() for e in exts}
    if exts & set(UNREAL_EXTS):
        return "unreal"
    if exts & set(UNITY_EXTS):
        return "unity"
    if exts & set(DAZ_EXTS):
        return "daz"
    return None


def _file_members(req: _Request, pack: _Found) -> list[sqlite3.Row]:
    """The file and its previews, which may sit beside it or in a preview folder."""
    folder = pack.path.rpartition("/")[0]
    shape = req.layout(pack.root)
    return [r for r in req.in_folder(pack.root, folder) if shape.unit_of(r["rel_path"]) == (pack.path, False)]


def _thumbs(rows: list[sqlite3.Row], pack: _Found) -> tuple[int | None, int | None]:
    """(a picture or contact sheet, else a file to stand in for one) of a file pack.
    A picture beside the archive is the cover it came with: it beats the archive's sheet."""
    ordered = sorted(rows, key=lambda r: (r["rel_path"] != pack.path, r["rel_path"]))
    picture = next((r["id"] for r in ordered if r["ext"] in THUMBNAIL_EXTS), None)
    if picture is not None:
        return picture, None
    drawn = carried = None
    for row in ordered:
        if row["ext"] in LISTABLE_ARCHIVE_EXTS and row["preview_state"] == 1:
            return row["id"], None
        if drawn is None and row["ext"] in DRAWN_EXTS:
            drawn = row["id"]
        if carried is None and row["ext"] in pack_grid.CARRIED_EXTS:
            carried = row["id"]
    return None, drawn or carried


def _stand_in(req: _Request, pack: _Found, engine: str | None, drawn: int | None) -> str | None:
    """The cover of a pack with no picture: Fab's (UE packs), a drawn file, then the
    .uasset thumbnails, as a grid when there are several (folders only)."""
    if engine == "unreal" and (fab := fab_cover_url(req.conn, pack.path)):
        return fab
    if drawn is not None:
        return f"/api/files/{drawn}/thumb"
    if not pack.is_dir:
        return None
    count, first, version = pack_grid.summary(req.conn, pack.root, pack.path)
    if count > 1:
        return pack_grid.url(pack.root, pack.path, version)
    return f"/api/files/{first}/thumb" if first is not None else None


def _caption(conn: sqlite3.Connection, ids: list[int]) -> str | None:
    ids = ids[:MAX_CAPTION_IDS]
    if not ids:
        return None
    row = conn.execute(
        f"SELECT text FROM captions WHERE text IS NOT NULL AND file_id IN ({','.join('?' * len(ids))}) LIMIT 1", ids
    ).fetchone()
    return " ".join(row[0].split()) if row else None


def describe(req: _Request, pack: _Found) -> dict:
    """A pack as an agent sees it."""
    links, own = {}, None
    if pack.is_dir:
        files, size, picture, drawn, engine, ids = _folder_pack(req, pack)
        kind = "folder"
        own = _lone_archive(req, pack, files)  # then the card shows it and a click opens it
        if own is not None and picture is None and own["preview_state"] == 1:
            picture = own["id"]
    else:
        rows = _file_members(req, pack)
        own = next((r for r in rows if r["rel_path"] == pack.path), None)
        files, size = len(rows), sum(r["size"] for r in rows)
        picture, drawn = _thumbs(rows, pack)
        engine = next((r["engine"] for r in rows if r["engine"]), None) or _engine_of(r["ext"] for r in rows)
        ids = [own["id"]] if own is not None else [r["id"] for r in rows]
        kind = "archive" if own is not None and own["ext"] in LISTABLE_ARCHIVE_EXTS else "file"
    if own is not None:
        links["detail"] = f"/api/agent/files/{own['id']}"
        links["download"] = f"/api/files/{own['id']}/download"
    cover = (
        f"/api/files/{picture}/thumb{cover_version(req.conn, picture)}" if picture is not None
        else _stand_in(req, pack, engine, drawn)
    )
    if cover is not None:
        links["thumb"] = cover
    category, _, name = pack.path.rpartition("/")
    hits = sorted(pack.hits)
    if kind == "archive":  # the files inside that matched, not the archive's own name
        inside = entry_hits(req.conn, own["id"], own["rel_path"], req.terms) if req.terms else []
        hits = inside + [h for h in hits if h != name]
    return {
        # The archive or file itself; for a folder, the one archive it holds, else None.
        "id": own["id"] if own is not None else None,
        "path": f"{pack.root}:/{pack.path}",
        "name": name,
        "category": category,
        "kind": kind,
        "files": files,
        "size": size,
        "dim": next((dim for prefix, dim in DIMS if pack.path.startswith(prefix)), None),
        "engine": engine,
        "caption": _caption(req.conn, ids),
        "tags": tags_of(req.conn, pack.root, pack.path),  # view (a hint only), style, themes; None if not tagged
        "match": pack.match,
        "hit_count": len(hits),  # an archive: its matching files inside (entry_hits caps them)
        "hits": hits[:MAX_HITS],
        "links": links,
    }


def _meant(req: _Request, ids: list[int], category: str) -> dict[tuple[str, str], _Found]:
    """Packs of semantic search's files, in its order."""
    if not ids:
        return {}
    where = {r[0]: (r[1], r[2]) for r in req.conn.execute(
        f"SELECT id, root, rel_path FROM files WHERE id IN ({','.join('?' * len(ids))})", ids)}
    return _group(req, [where[i] for i in ids if i in where], [], category)


def _tagged(conn: sqlite3.Connection, view: str, style: str) -> set[tuple[str, str]]:
    """(root, path) of the packs tagged with this view and style ("" for any)."""
    rows = conn.execute(
        "SELECT root, path FROM pack_tags WHERE (? = '' OR view = ?) AND (? = '' OR style = ?)",
        (view, view, style, style),
    )
    return {(r[0], r[1]) for r in rows}


def pack_facets(conn: sqlite3.Connection) -> dict:
    """What the pack page can filter by: the category folders as a tree, in order, and the
    view and style tags, each with how many packs it holds."""
    folders: dict[str, int] = {}
    for pack in _every_pack(_Request(conn, []), ""):
        parts = pack.path.split("/")[:-1]
        for depth in range(1, len(parts) + 1):
            key = "/".join(parts[:depth])
            folders[key] = folders.get(key, 0) + 1
    categories = [{"path": p, "count": folders[p]} for p in sorted(folders, key=lambda p: (p.casefold().split("/"), p))]

    def counted(column: str, order: tuple[str, ...]) -> list[dict]:
        rows = conn.execute(f"SELECT {column}, COUNT(*) FROM pack_tags GROUP BY {column}").fetchall()
        rank = {v: i for i, v in enumerate(order)}
        rows = sorted(rows, key=lambda r: (-r[1], rank.get(r[0], len(order)), r[0]))
        return [{"value": r[0], "count": r[1]} for r in rows]

    return {
        "categories": categories,
        "views": counted("view", VIEWS),
        "styles": counted("style", STYLES),
        "tagged": conn.execute("SELECT COUNT(*) FROM pack_tags").fetchone()[0],
    }


def search_packs(
    conn: sqlite3.Connection, query: str, category: str = "", limit: int = 20, offset: int = 0,
    meaning: list[int] | None = None, view: str = "", style: str = "", sort: str = "",
) -> PackResult:
    """Packs for `query`; `meaning` is semantic search's file ids, best first, if any.
    `view` and `style` keep only the packs tagged so (untagged ones drop out). `sort`
    "new": the packs that came in last first, instead of best match (or path) first."""
    terms = parse_terms(query)
    req = _Request(conn, terms)
    if terms:
        where, params = _where_with_terms(terms, None)
        rows = conn.execute(f"SELECT f.root, f.rel_path FROM files f {where}", params).fetchall()
        ranked = _ranked(_group(req, rows, terms, category), _meant(req, meaning or [], category))
    else:
        ranked = _every_pack(req, category)
    if view or style:
        fits = _tagged(conn, view, style)
        ranked = [p for p in ranked if (p.root, p.path) in fits]
    if sort == "new":
        newest = _newest(req)
        ranked = sorted(ranked, key=lambda p: -newest.get((p.root, p.path), 0))
    start = max(0, offset)
    page = ranked[start : start + max(1, min(limit, MAX_PACKS))]
    return PackResult(total=len(ranked), packs=[describe(req, p) for p in page])
