import io
import os
import tarfile
import zipfile

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from assetindex.archive_index import index_archives
from assetindex.archive_previews import build_previews, choose_candidates, support_covers
from assetindex.config import Settings
from assetindex.db import connect
from assetindex.extract import find_bsdtar
from assetindex.scanner import scan_root
from assetindex.thumbs import archive_preview_dir, sheet_path
from assetindex.web import create_app

TOOL = find_bsdtar()
needs_bsdtar = pytest.mark.skipif(TOOL is None, reason="bsdtar not installed")
GUID_A = "a" * 32
GUID_B = "b" * 32


def _png(color=(255, 0, 0, 255), size=(16, 16)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, "PNG")
    return buf.getvalue()


def _zip(path, members):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return path


def _tar_add(tar, name, data):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


@pytest.fixture
def preview_root(tmp_path):
    root = tmp_path / "packs"
    _zip(root / "icons.zip", {
        "Icons/sword.png": _png((255, 0, 0, 255)),
        "Icons/shield.png": _png((0, 255, 0, 255)),
        "FX/slash.png": _png((0, 0, 255, 255)),
        "readme.txt": b"hi",
    })
    _zip(root / "sounds.zip", {"a.wav": b"RIFF"})
    _zip(root / "fake.zip", {"bad.png": b"not a png"})
    unity = root / "fx.unitypackage"
    with tarfile.open(unity, "w:gz") as tar:
        for guid, path in ((GUID_A, "Assets/FX/Slash.prefab"), (GUID_B, "Assets/FX/Spark.mat")):
            _tar_add(tar, f"{guid}/pathname", path.encode())
            _tar_add(tar, f"{guid}/asset", b"x")
            _tar_add(tar, f"{guid}/preview.png", _png())
        _tar_add(tar, "../evil/pathname", b"Assets/Evil.prefab")  # not a GUID: no preview file
        _tar_add(tar, "../evil/asset", b"x")
        _tar_add(tar, "../evil/preview.png", _png())
    return root


def _ids(conn):
    return {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM files")}


def _state(conn, name):
    return conn.execute(
        "SELECT a.preview_state FROM archives a JOIN files f ON f.id = a.file_id WHERE f.name = ?", (name,)
    ).fetchone()[0]


def _build(conn, root, thumb_dir, tool=TOOL):
    scan_root(conn, "art", root)
    index_archives(conn, "art", root)
    return build_previews(conn, "art", root, thumb_dir, tool)


def test_stop_comes_before_an_archive_so_previews_stay_pending(conn, preview_root, tmp_path):
    from assetindex.scan_request import ScanStopped

    scan_root(conn, "art", preview_root)
    index_archives(conn, "art", preview_root)

    with pytest.raises(ScanStopped):
        build_previews(conn, "art", preview_root, tmp_path / "thumbs", TOOL, should_stop=lambda: True)

    assert _state(conn, "icons.zip") is None
    assert conn.execute("SELECT COUNT(*) FROM scan_attempts").fetchone()[0] == 0


def test_previews_report_progress(conn, preview_root, tmp_path):
    seen = []
    scan_root(conn, "art", preview_root)
    index_archives(conn, "art", preview_root)

    build_previews(conn, "art", preview_root, tmp_path / "thumbs", TOOL,
                   progress=lambda phase, done, total: seen.append((phase, done, total)))

    assert seen and seen[-1][0] == "previews" and seen[-1][1] == seen[-1][2]


def test_choose_candidates_spreads_folders_and_skips_junk():
    entries = [
        (1, "A/a1.png", 10),
        *[(10 + i, f"A/walk_0{i}.png", 10) for i in range(1, 7)],  # one sequence = one candidate
        (20, "B/b.png", 10),
        (21, "__MACOSX/A/._a1.png", 10),
        (22, "C/._hidden.png", 10),
        (23, "C/huge.png", 10**9),
        (24, "C/notes.txt", 10),
    ]

    assert [path for _, path in choose_candidates(entries, limit=5)] == ["A/a1.png", "B/b.png", "A/walk_01.png"]


@needs_bsdtar
def test_sheet_built_once_for_archive_with_images(conn, preview_root, tmp_path):
    thumbs = tmp_path / "thumbs"
    stats = _build(conn, preview_root, thumbs)

    ids = _ids(conn)
    mtime = conn.execute("SELECT mtime FROM files WHERE id = ?", (ids["icons.zip"],)).fetchone()[0]
    assert sheet_path(thumbs, ids["icons.zip"], mtime).exists()
    assert _state(conn, "icons.zip") == 1
    assert _state(conn, "sounds.zip") == 0
    assert _state(conn, "fake.zip") == 0  # images that don't decode
    assert stats.built == 2  # icons.zip + unitypackage

    again = build_previews(conn, "art", preview_root, thumbs, TOOL)
    assert again.built == again.empty == 0


def test_without_bsdtar_zip_previews_stay_pending(conn, preview_root, tmp_path):
    stats = _build(conn, preview_root, tmp_path / "thumbs", tool=None)

    assert _state(conn, "icons.zip") is None  # retried once bsdtar is installed
    assert _state(conn, "fx.unitypackage") == 1  # needs no external tool
    assert stats.skipped == 3


def test_unitypackage_previews_only_for_real_guids(conn, preview_root, tmp_path):
    thumbs = tmp_path / "thumbs"
    _build(conn, preview_root, thumbs, tool=None)

    file_id = _ids(conn)["fx.unitypackage"]
    files = sorted(p.name for p in archive_preview_dir(thumbs, file_id).iterdir())
    assert len([f for f in files if f.startswith("u_")]) == 2
    assert any(f.startswith("sheet_") for f in files)
    assert not (tmp_path / "evil").exists()


@needs_bsdtar
def test_relisted_archive_gets_fresh_previews(conn, preview_root, tmp_path):
    thumbs = tmp_path / "thumbs"
    _build(conn, preview_root, thumbs)
    icons = _zip(preview_root / "icons.zip", {"Only/one.png": _png()})
    os.utime(icons, (1_000_000_000, 1_000_000_000))

    _build(conn, preview_root, thumbs)

    file_id = _ids(conn)["icons.zip"]
    assert _state(conn, "icons.zip") == 1
    assert [p.name for p in archive_preview_dir(thumbs, file_id).iterdir()] == ["sheet_1000000000.webp"]


@needs_bsdtar
def test_web_serves_sheet_and_entry_thumbnails(preview_root, tmp_path):
    settings = Settings(roots={"art": preview_root}, data_dir=tmp_path / "data")
    with TestClient(create_app(settings)) as client:
        conn = connect(settings.db_path)
        _build(conn, preview_root, settings.thumb_dir)
        ids = _ids(conn)
        conn.close()

        sheet = client.get(f"/api/files/{ids['icons.zip']}/thumb")
        assert sheet.status_code == 200 and sheet.headers["content-type"] == "image/webp"
        item = client.get("/api/search", params={"q": "icons"}).json()["items"][0]
        assert item["sheet"] == 1

        entries = client.get(f"/api/files/{ids['icons.zip']}/entries").json()["entries"]
        by_path = {e["path"]: e for e in entries}
        png = by_path["Icons/sword.png"]
        thumb = client.get(f"/api/files/{ids['icons.zip']}/entries/{png['id']}/thumb")
        assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/webp"
        txt = by_path["readme.txt"]
        assert client.get(f"/api/files/{ids['icons.zip']}/entries/{txt['id']}/thumb").status_code == 415
        # An entry id must belong to the archive in the URL.
        assert client.get(f"/api/files/{ids['sounds.zip']}/entries/{png['id']}/thumb").status_code == 404

        unity = client.get(f"/api/files/{ids['fx.unitypackage']}/entries").json()["entries"]
        prefab = next(e for e in unity if e["path"] == "Assets/FX/Slash.prefab")
        assert client.get(f"/api/files/{ids['fx.unitypackage']}/entries/{prefab['id']}/thumb").status_code == 200

        assert client.get(f"/api/files/{ids['sounds.zip']}/thumb").status_code == 415


@needs_bsdtar
def test_entry_pictures_come_large_for_the_big_view(tmp_path):
    root = tmp_path / "packs"
    _zip(root / "chars.zip", {"Preview.png": _png(size=(1000, 600))})
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")
    with TestClient(create_app(settings)) as client:
        conn = connect(settings.db_path)
        _build(conn, root, settings.thumb_dir)
        file_id = _ids(conn)["chars.zip"]
        conn.close()
        entry = client.get(f"/api/files/{file_id}/entries").json()["entries"][0]
        url = f"/api/files/{file_id}/entries/{entry['id']}/thumb"

        small = client.get(url)
        large = client.get(url, params={"size": "large"})
        small_again = client.get(url)  # the large one is cached apart from the small one

        assert Image.open(io.BytesIO(small.content)).size == (160, 96)
        assert large.status_code == 200 and Image.open(io.BytesIO(large.content)).size == (1000, 600)
        assert Image.open(io.BytesIO(small_again.content)).size == (160, 96)
        assert client.get(url, params={"size": "huge"}).status_code == 422


def test_tiny_sprites_are_scaled_up_crisply_in_sheet(tmp_path):
    from assetindex.thumbs import compose_sheet

    target = tmp_path / "sheet.webp"
    compose_sheet([Image.new("RGBA", (8, 8), (255, 0, 0, 255))], target)

    with Image.open(target) as sheet:
        box = sheet.getchannel("A").getbbox()
    assert box[2] - box[0] >= 300  # 8px sprite fills the 320px cell, not a dot in the middle


def test_io_error_on_one_archive_does_not_abort_and_stays_pending(conn, preview_root, tmp_path, monkeypatch):
    from assetindex import archive_previews

    def broken(path, guids, max_bytes_each):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(archive_previews, "read_unity_previews", broken)
    stats = _build(conn, preview_root, tmp_path / "thumbs", tool=None)

    assert _state(conn, "fx.unitypackage") is None
    assert stats.skipped == 4  # 3 zips without bsdtar + the unreadable unitypackage


def test_timeouts_leave_preview_pending(conn, preview_root, tmp_path, monkeypatch):
    from assetindex import archive_previews
    from assetindex.extract import ExtractTimeout

    def slow(*args, **kwargs):
        raise ExtractTimeout("too slow")

    monkeypatch.setattr(archive_previews, "read_member", slow)
    _build(conn, preview_root, tmp_path / "thumbs", tool="bsdtar")

    assert _state(conn, "icons.zip") is None  # transient: retried next scan
    assert _state(conn, "sounds.zip") == 0  # nothing to try at all


def test_an_archive_timing_out_scan_after_scan_is_given_up(conn, preview_root, tmp_path, monkeypatch):
    """A big solid 7z times out every time: it must not cost every scan minutes for ever."""
    from assetindex import archive_previews
    from assetindex.extract import ExtractTimeout

    def slow(*args, **kwargs):
        raise ExtractTimeout("too slow")

    monkeypatch.setattr(archive_previews, "read_member", slow)
    for _ in range(archive_previews.MAX_POSTPONED - 1):
        _build(conn, preview_root, tmp_path / "thumbs", tool="bsdtar")
        assert _state(conn, "icons.zip") is None
    _build(conn, preview_root, tmp_path / "thumbs", tool="bsdtar")

    assert _state(conn, "icons.zip") == 0  # nothing to show, not tried again


def test_archives_set_aside_get_no_previews(conn, tmp_path):
    root = tmp_path / "packs"
    for folder in ("_待删除", "_Duplicates", "02_3D"):
        _zip(root / folder / "icons.zip", {"Icons/sword.png": _png()})

    stats = _build(conn, root, tmp_path / "thumbs", tool="bsdtar")

    states = dict(conn.execute(
        "SELECT f.rel_path, a.preview_state FROM archives a JOIN files f ON f.id = a.file_id").fetchall())
    assert states["_待删除/icons.zip"] is None and states["_Duplicates/icons.zip"] is None
    assert stats.built + stats.empty + stats.skipped == 1  # only the one in 02_3D was looked at


@needs_bsdtar
def test_failed_entry_extraction_is_not_retried_immediately(preview_root, tmp_path, monkeypatch):
    from assetindex import web
    from assetindex.extract import ExtractError

    settings = Settings(roots={"art": preview_root}, data_dir=tmp_path / "data")
    calls = []

    def failing(*args, **kwargs):
        calls.append(args)
        raise ExtractError("corrupt")

    with TestClient(create_app(settings)) as client:
        conn = connect(settings.db_path)
        _build(conn, preview_root, settings.thumb_dir)
        file_id = _ids(conn)["icons.zip"]
        entry_id = conn.execute(
            "SELECT id FROM archive_entries WHERE path = 'Icons/sword.png'"
        ).fetchone()[0]
        conn.close()
        monkeypatch.setattr(web, "read_member", failing)

        for _ in range(3):
            assert client.get(f"/api/files/{file_id}/entries/{entry_id}/thumb").status_code == 415
        assert len(calls) == 1


@needs_bsdtar
def test_uasset_thumbnails_feed_sheets_entries_and_loose_files(tmp_path):
    from tests.test_uasset import make_uasset

    root = tmp_path / "ue"
    _zip(root / "pack.zip", {
        "5.1/FX/Blueprints/BP_sword.uasset": make_uasset("JPEG"),
        "5.1/FX/Particles/P_spark.uasset": make_uasset("JPEG")[:4] + b"\0" * 64,  # no thumbnail
    })
    loose = root / "Content" / "BP_loose.uasset"
    loose.parent.mkdir(parents=True)
    loose.write_bytes(make_uasset("PNG"))
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")

    with TestClient(create_app(settings)) as client:
        conn = connect(settings.db_path)
        _build(conn, root, settings.thumb_dir)
        ids = _ids(conn)
        entries = {r["path"]: r["id"] for r in conn.execute("SELECT id, path FROM archive_entries")}
        conn.close()

        assert _state_of(settings, "pack.zip") == 1
        pack = ids["pack.zip"]
        ok = client.get(f"/api/files/{pack}/entries/{entries['5.1/FX/Blueprints/BP_sword.uasset']}/thumb")
        assert ok.status_code == 200 and ok.headers["content-type"] == "image/webp"
        none = client.get(f"/api/files/{pack}/entries/{entries['5.1/FX/Particles/P_spark.uasset']}/thumb")
        assert none.status_code == 415
        assert client.get(f"/api/files/{ids['BP_loose.uasset']}/thumb").status_code == 200


def _state_of(settings, name):
    conn = connect(settings.db_path)
    try:
        return _state(conn, name)
    finally:
        conn.close()


def test_files_that_are_no_picture_leave_room_for_drawn_ones():
    """Modular Dungeon 2: 90 .obj beside 90 .mtl; the .mtl once filled every slot."""
    entries = [(i, f"Set/m{i:02d}.mtl", 10) for i in range(40)] + [(100, "Set/wall.obj", 10)]

    assert choose_candidates(entries, limit=15) == [(100, "Set/wall.obj")]


def test_real_images_are_tried_before_uassets():
    entries = [(1, "A/BP.uasset", 10), (2, "B/M.uasset", 10), (3, "C/icon.png", 10)]

    assert [p for _, p in choose_candidates(entries, limit=2)] == ["C/icon.png", "A/BP.uasset"]


@needs_bsdtar
def test_single_image_fills_the_whole_cover(conn, tmp_path):
    root = tmp_path / "packs"
    _zip(root / "one.zip", {"cover.png": _png(size=(400, 400))})
    thumbs = tmp_path / "thumbs"

    _build(conn, root, thumbs)

    file_id = _ids(conn)["one.zip"]
    mtime = conn.execute("SELECT mtime FROM files WHERE id = ?", (file_id,)).fetchone()[0]
    with Image.open(sheet_path(thumbs, file_id, mtime)) as sheet:
        box = sheet.getchannel("A").getbbox()
    assert box[2] - box[0] >= 300  # not a half-size picture in the middle


@needs_bsdtar
def test_covers_from_an_older_layout_are_rebuilt_once(conn, preview_root, tmp_path):
    thumbs = tmp_path / "thumbs"
    _build(conn, preview_root, thumbs)
    with conn:
        conn.execute("UPDATE archives SET sheet_version = NULL")  # as left by an older release

    rebuilt = build_previews(conn, "art", preview_root, thumbs, TOOL)

    assert rebuilt.built == 1  # icons.zip; unitypackage previews are already full size
    assert _state(conn, "icons.zip") == 1 and _state(conn, "sounds.zip") == 0
    again = build_previews(conn, "art", preview_root, thumbs, TOOL)
    assert again.built == again.empty == 0


@needs_bsdtar
@pytest.mark.parametrize("failure", ["broken", "slow"])
def test_failed_rebuild_keeps_the_old_cover(conn, preview_root, tmp_path, monkeypatch, failure):
    from assetindex import archive_previews
    from assetindex.extract import ExtractError, ExtractTimeout

    thumbs = tmp_path / "thumbs"
    _build(conn, preview_root, thumbs)
    with conn:
        conn.execute("UPDATE archives SET sheet_version = NULL")
    file_id = _ids(conn)["icons.zip"]
    mtime = conn.execute("SELECT mtime FROM files WHERE id = ?", (file_id,)).fetchone()[0]

    def fail(*args, **kwargs):
        raise (ExtractError("flaky storage") if failure == "broken" else ExtractTimeout("too slow"))

    monkeypatch.setattr(archive_previews, "read_member", fail)
    build_previews(conn, "art", preview_root, thumbs, TOOL)

    assert sheet_path(thumbs, file_id, mtime).exists()
    assert _state(conn, "icons.zip") == 1


SVG_ICON = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><path fill="#fff" d="M8 8h48v48H8z"/></svg>'
OBJ_TRIANGLES = b"v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n"


@needs_bsdtar
def test_svg_icons_and_obj_models_make_a_cover(tmp_path):
    root = tmp_path / "packs"
    _zip(root / "icons.zip", {f"icons/{n}.svg": SVG_ICON for n in ("a", "b")})
    _zip(root / "dungeon.zip", {"Set/wall.obj": OBJ_TRIANGLES, "Set/wall.mtl": b"newmtl x\n"})
    loose = root / "loose"
    loose.mkdir()
    (loose / "badge.svg").write_bytes(SVG_ICON)
    (loose / "crate.obj").write_bytes(OBJ_TRIANGLES)
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")

    with TestClient(create_app(settings)) as client:
        conn = connect(settings.db_path)
        stats = _build(conn, root, settings.thumb_dir)
        ids = _ids(conn)
        entry = conn.execute("SELECT id FROM archive_entries WHERE path = 'icons/a.svg'").fetchone()[0]
        conn.close()

        assert stats.built == 2
        assert _state_of(settings, "icons.zip") == 1 and _state_of(settings, "dungeon.zip") == 1
        assert client.get(f"/api/files/{ids['icons.zip']}/entries/{entry}/thumb").status_code == 200
        assert client.get(f"/api/files/{ids['badge.svg']}/thumb").status_code == 200
        assert client.get(f"/api/files/{ids['crate.obj']}/thumb").status_code == 200


@needs_bsdtar
def test_empty_archives_holding_svg_or_obj_are_tried_again_once(conn, tmp_path):
    """Built before svg and obj could be drawn: they were judged to have no picture."""
    root = tmp_path / "packs"
    from tests.test_uasset import make_uasset

    _zip(root / "icons.zip", {"icons/a.svg": SVG_ICON})
    _zip(root / "ue.zip", {"BP.uasset": make_uasset("PNG"), **{f"m{i}.umap": b"x" for i in range(20)}})
    _zip(root / "sounds.zip", {"a.wav": b"RIFF"})
    thumbs = tmp_path / "thumbs"
    _build(conn, root, thumbs)
    with conn:
        conn.execute("UPDATE archives SET preview_state = 0, sheet_version = 2")  # as left by the last release

    again = build_previews(conn, "art", root, thumbs, TOOL)

    assert again.built == 2 and again.empty == 0  # icons.zip and ue.zip: sounds.zip is not retried
    assert _state(conn, "ue.zip") == 1
    assert _state(conn, "icons.zip") == 1 and _state(conn, "sounds.zip") == 0
    last = build_previews(conn, "art", root, thumbs, TOOL)
    assert last.built == last.empty == 0


@needs_bsdtar
def test_fbx_models_make_a_cover_and_old_empty_ones_are_retried(conn, tmp_path):
    from tests.test_fbx_model import cube_scene

    root = tmp_path / "packs"
    _zip(root / "props.zip", {"Props/crate.fbx": cube_scene(), "Props/readme.txt": b"hi"})
    _zip(root / "icons.zip", {"icons/a.svg": SVG_ICON})
    thumbs = tmp_path / "thumbs"
    first = _build(conn, root, thumbs)
    assert first.built == 2
    with conn:  # as left by the release that drew svg but not fbx
        conn.execute("UPDATE archives SET preview_state = 0, sheet_version = 3")

    again = build_previews(conn, "art", root, thumbs, TOOL)

    assert again.built == 1 and _state(conn, "props.zip") == 1  # icons.zip was retried already


@needs_bsdtar
def test_hdr_skies_make_a_cover_and_a_loose_thumbnail(tmp_path):
    from tests.test_hdr import _sky

    root = tmp_path / "packs"
    _zip(root / "skies.zip", {"sky_2k.hdr": _sky(), "readme.txt": b"hi"})
    (root / "loose.hdr").write_bytes(_sky())
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")

    with TestClient(create_app(settings)) as client:
        conn = connect(settings.db_path)
        _build(conn, root, settings.thumb_dir)
        ids = _ids(conn)
        kind = conn.execute("SELECT kind FROM files WHERE name = 'loose.hdr'").fetchone()[0]
        conn.close()

        assert _state_of(settings, "skies.zip") == 1 and kind == "image"
        assert client.get(f"/api/files/{ids['loose.hdr']}/thumb").status_code == 200


@needs_bsdtar
def test_exr_maps_make_a_cover(conn, tmp_path):
    from tests.test_exr import make_exr

    root = tmp_path / "packs"
    rough = make_exr(tmp_path, {"Y": np.full((8, 8), 0.5)})
    _zip(root / "crate.zip", {"textures/crate_rough_1k.exr": rough, "crate.blend": b"x"})

    stats = _build(conn, root, tmp_path / "thumbs")

    assert stats.built == 1 and _state(conn, "crate.zip") == 1


def _sheet_colors(thumbs, conn, name):
    file_id = _ids(conn)[name]
    mtime = conn.execute("SELECT mtime FROM files WHERE id = ?", (file_id,)).fetchone()[0]
    sheet = Image.open(sheet_path(thumbs, file_id, mtime)).convert("RGBA")
    counts = {}
    for count, (r, g, b, a) in sheet.getcolors(1 << 20):
        hue = GREEN[:3] if g > 200 and r < 60 else RED[:3] if r > 200 and g < 60 else None  # webp is lossy
        if a == 255 and hue:
            counts[hue] = counts.get(hue, 0) + count
    return {hue for hue, count in counts.items() if count >= 500}  # not just blended edges


GREEN, RED = (0, 255, 0, 255), (255, 0, 0, 255)


@needs_bsdtar
def test_a_preview_or_cover_picture_is_the_whole_cover(conn, tmp_path):
    root = tmp_path / "packs"
    _zip(root / "kenney.zip", {"Preview.png": _png(GREEN), "Skins/a.png": _png(RED), "Skins/b.png": _png(RED)})
    _zip(root / "market.rar.zip", {"Pack/Cover.jpg": _png(GREEN), "Pack/Textures/t.png": _png(RED)})
    thumbs = tmp_path / "thumbs"

    _build(conn, root, thumbs)

    assert _sheet_colors(thumbs, conn, "kenney.zip") == {GREEN[:3]}
    assert _sheet_colors(thumbs, conn, "market.rar.zip") == {GREEN[:3]}


@needs_bsdtar
def test_previews_of_single_items_still_make_a_sheet(conn, tmp_path):
    root = tmp_path / "packs"
    _zip(root / "items.zip", {"A/preview.png": _png(GREEN), "B/preview.png": _png(RED)})  # one per item
    _zip(root / "deep.zip", {"Pack/Item/preview.png": _png(GREEN), "Pack/x.png": _png(RED)})
    _zip(root / "broken.zip", {"Preview.png": b"not a png", "x.png": _png(RED)})
    thumbs = tmp_path / "thumbs"

    _build(conn, root, thumbs)

    assert _sheet_colors(thumbs, conn, "items.zip") == {GREEN[:3], RED[:3]}
    assert _sheet_colors(thumbs, conn, "deep.zip") == {GREEN[:3], RED[:3]}
    assert _sheet_colors(thumbs, conn, "broken.zip") == {RED[:3]}  # falls back to the sheet


@needs_bsdtar
def test_old_sheets_are_redone_only_where_a_preview_picture_is(conn, tmp_path):
    root = tmp_path / "packs"
    _zip(root / "kenney.zip", {"Preview.png": _png(GREEN), "a.png": _png(RED)})
    _zip(root / "plain.zip", {"a.png": _png(RED), "b.png": _png(RED)})
    thumbs = tmp_path / "thumbs"
    _build(conn, root, thumbs)
    conn.execute("UPDATE archives SET sheet_version = 6")  # built before covers were picked by name

    again = build_previews(conn, "art", root, thumbs, TOOL)
    once_more = build_previews(conn, "art", root, thumbs, TOOL)

    assert again.built == 1 and once_more.built == 0


@needs_bsdtar
def test_a_daz_store_picture_is_the_cover(conn, tmp_path):
    """DAZ products carry their store picture in Runtime/Support; a bundle one per product."""
    root = tmp_path / "packs"
    people = {f"Content/People/Genesis 8 Female/Poses/p{i}.png": _png(RED) for i in range(9)}
    _zip(root / "adel.zip", {"Content/Runtime/Support/DAZ_3D_84628_Adel.jpg": _png(GREEN), **people})
    _zip(root / "bundle.zip", {"runtime/support/A.png": _png(GREEN), "Runtime/Support/B.png": _png(GREEN),
                               **people})
    thumbs = tmp_path / "thumbs"

    _build(conn, root, thumbs)

    assert _sheet_colors(thumbs, conn, "adel.zip") == {GREEN[:3]}
    assert _sheet_colors(thumbs, conn, "bundle.zip") == {GREEN[:3]}


def test_support_covers_only_take_pictures_right_in_runtime_support():
    entries = [(1, "Content/Runtime/Support/a.jpg", 10), (2, "Content/Runtime/Support/a.dsx", 10),
               (3, "Content/Runtime/Support/x/b.jpg", 10), (4, "Runtime/Textures/c.jpg", 10),
               (5, "MyRuntime/Support/d.jpg", 10)]

    assert support_covers(entries) == ["Content/Runtime/Support/a.jpg"]


@needs_bsdtar
def test_old_sheets_are_redone_once_where_a_daz_store_picture_is(conn, tmp_path):
    root = tmp_path / "packs"
    _zip(root / "adel.zip", {"Content/Runtime/Support/Adel.jpg": _png(GREEN), "a.png": _png(RED)})
    _zip(root / "plain.zip", {"a.png": _png(RED), "b.png": _png(RED)})
    thumbs = tmp_path / "thumbs"
    _build(conn, root, thumbs)
    conn.execute("UPDATE archives SET sheet_version = 7")  # built before store pictures were covers

    again = build_previews(conn, "art", root, thumbs, TOOL)
    once_more = build_previews(conn, "art", root, thumbs, TOOL)

    assert again.built == 1 and once_more.built == 0


@needs_bsdtar
def test_cover_links_change_when_a_sheet_is_redone(preview_root, tmp_path):
    from assetindex.archive_previews import SHEET_VERSION

    settings = Settings(roots={"art": preview_root}, data_dir=tmp_path / "data")
    with TestClient(create_app(settings)) as client:
        conn = connect(settings.db_path)
        _build(conn, preview_root, settings.thumb_dir)
        conn.close()

        packs = {p["name"]: p for p in client.get("/api/agent/packs").json()["packs"]}
        item = client.get("/api/search", params={"q": "icons"}).json()["items"][0]

        assert packs["icons.zip"]["links"]["thumb"].endswith(f"/thumb?v={SHEET_VERSION}")
        assert item["sheet_version"] == SHEET_VERSION


@needs_bsdtar
def test_sounds_inside_an_archive_play_in_the_browser(tmp_path, monkeypatch):
    from assetindex import web

    root = tmp_path / "packs"
    _zip(root / "sfx.zip", {"Audio/click.ogg": b"OggS sound", "Audio/hit.wav": b"RIFF wave", "readme.txt": b"hi"})
    _zip(root / "other.zip", {"x.ogg": b"OggS"})
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")
    with TestClient(create_app(settings)) as client:
        conn = connect(settings.db_path)
        _build(conn, root, settings.thumb_dir)
        ids = _ids(conn)
        conn.close()
        entries = {e["path"]: e["id"] for e in client.get(f"/api/files/{ids['sfx.zip']}/entries").json()["entries"]}
        url = f"/api/files/{ids['sfx.zip']}/entries/{{}}/audio"

        ogg = client.get(url.format(entries["Audio/click.ogg"]))
        wav = client.get(url.format(entries["Audio/hit.wav"]))

        assert ogg.status_code == 200 and ogg.content == b"OggS sound"
        assert ogg.headers["content-type"] == "audio/ogg"
        assert ogg.headers["x-content-type-options"] == "nosniff"
        assert wav.headers["content-type"] == "audio/wav"
        assert client.get(url.format(entries["readme.txt"])).status_code == 415
        # An entry id must belong to the archive in the URL.
        other = client.get(f"/api/files/{ids['other.zip']}/entries").json()["entries"][0]["id"]
        assert client.get(url.format(other)).status_code == 404

        monkeypatch.setattr(web, "MAX_ENTRY_AUDIO_BYTES", 3)
        assert client.get(url.format(entries["Audio/click.ogg"])).status_code == 413
