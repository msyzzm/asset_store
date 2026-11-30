"""Search by pack: every hit belongs to a pack (a folder or an archive with its previews),
and a pack is one result however many of its files match."""
import zipfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from assetindex import pack_grid, packs
from assetindex.archive_index import index_archives
from assetindex.config import Settings
from assetindex.db import connect
from assetindex.scanner import scan_root
from assetindex.tags import Tags, save_tags
from assetindex.web import create_app

ROBOTS = "02_3D/Characters/Rbots - 机器人角色"


def _write(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _zip(path, members):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name in members:
            z.writestr(name, b"data")


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "lib"
    city = root / "02_3D/Environments/SteamPunk City - 蒸汽朋克城市"
    for name in ("Content/Maps/City.umap", "Content/Textures/T_Brick.uasset"):
        _write(city / name)
    Image.new("RGB", (8, 8)).save(city / "preview.png")
    for i in range(12):  # an unpacked pack: many files, each a hit
        _write(root / ROBOTS / f"Content/Anim/Rbot_Steam_{i:02d}.uasset")
    _zip(root / "02_3D/Props/Gear Props - 齿轮道具.zip", ["Props/steam_valve.fbx", "Props/gear.fbx"])
    Image.new("RGB", (8, 8)).save(root / "02_3D/Props/Gear Props - 齿轮道具.png")
    _zip(root / "01_2D/Environments/Dungeon - 地牢瓦片.zip", ["topdown/dungeon.png"])
    _zip(root / "_待删除/Steam Old.zip", ["steam.txt"])
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")
    conn = connect(settings.db_path)
    scan_root(conn, "art", root)
    index_archives(conn, "art", root)
    yield conn, settings
    conn.close()


def _paths(result):
    return [p["path"] for p in result.packs]


def test_a_pack_is_one_result_and_its_own_name_ranks_first(lib):
    conn, _ = lib

    result = packs.search_packs(conn, "steam")

    assert _paths(result) == [
        "art:/02_3D/Environments/SteamPunk City - 蒸汽朋克城市",  # the name says it
        f"art:/{ROBOTS}",  # 12 files inside say it
        "art:/02_3D/Props/Gear Props - 齿轮道具.zip",  # one file inside
    ]
    assert result.total == 3
    robots = result.packs[1]
    assert robots["match"] == "inside" and robots["hit_count"] == 12
    assert len(robots["hits"]) == packs.MAX_HITS and robots["hits"][0] == "Content/Anim/Rbot_Steam_00.uasset"
    assert result.packs[0]["match"] == "name"
    assert result.packs[2]["hits"] == ["Props/steam_valve.fbx"]  # inside the archive, not its own name
    assert result.packs[2]["hit_count"] == 1 and result.packs[2]["id"] and result.packs[0]["id"] is None


def test_the_page_opens_a_pack_by_its_id_or_its_folder(lib):
    conn, settings = lib
    client = TestClient(create_app(settings))
    gears = packs.search_packs(conn, "齿轮").packs[0]

    card = client.get(f"/api/files/{gears['id']}/card").json()
    inside = client.get("/api/search", params={"prefix": ROBOTS, "limit": 50}).json()

    assert card["rel_path"] == "02_3D/Props/Gear Props - 齿轮道具.zip" and card["entry_count"] == 2
    assert inside["total"] == 12 and all(i["rel_path"].startswith(ROBOTS + "/") for i in inside["items"])
    assert client.get("/api/files/999999/card").status_code == 404


def test_set_aside_packs_are_never_offered(lib):
    conn, _ = lib

    assert all("_待删除" not in p for p in _paths(packs.search_packs(conn, "steam")))


def test_a_pack_tells_what_it_is(lib):
    conn, _ = lib

    city = packs.search_packs(conn, "蒸汽朋克").packs[0]
    gears = packs.search_packs(conn, "齿轮").packs[0]

    assert city["kind"] == "folder" and city["files"] == 3 and city["dim"] == "3D" and city["engine"] == "unreal"
    assert city["category"] == "02_3D/Environments" and city["name"] == "SteamPunk City - 蒸汽朋克城市"
    assert gears["kind"] == "archive" and gears["files"] == 2  # the zip and its preview
    assert gears["links"]["detail"].startswith("/api/agent/files/") and "thumb" in gears["links"]
    assert packs.search_packs(conn, "地牢").packs[0]["dim"] == "2D"


@pytest.mark.parametrize(
    ("exts", "engine"),
    [
        (["duf", "png"], "daz"),  # an installed DAZ content folder
        (["DSF"], "daz"),
        (["uasset", "duf"], "unreal"),
        (["prefab"], "unity"),
        (["png", "fbx"], None),
    ],
)
def test_a_folder_pack_engine_comes_from_its_files(exts, engine):
    assert packs._engine_of(exts) == engine


def test_category_filter_and_paging(lib):
    conn, _ = lib

    assert _paths(packs.search_packs(conn, "steam", category="02_3D/Props")) == ["art:/02_3D/Props/Gear Props - 齿轮道具.zip"]
    page = packs.search_packs(conn, "steam", limit=1, offset=1)
    assert page.total == 3 and _paths(page) == [f"art:/{ROBOTS}"]


def test_after_the_named_packs_meaning_orders_the_rest(lib):
    conn, _ = lib
    ids = dict(conn.execute("SELECT name, id FROM files"))
    meaning = [ids["Dungeon - 地牢瓦片.zip"], ids["Gear Props - 齿轮道具.zip"], ids["T_Brick.uasset"]]

    result = packs.search_packs(conn, "steam", meaning=meaning)

    assert _paths(result) == [
        "art:/02_3D/Environments/SteamPunk City - 蒸汽朋克城市",  # its name says it: first, whatever the meaning
        "art:/01_2D/Environments/Dungeon - 地牢瓦片.zip",  # closest in meaning
        "art:/02_3D/Props/Gear Props - 齿轮道具.zip",  # a word inside, and close in meaning
        f"art:/{ROBOTS}",  # words inside only: 12 hits, but nothing in meaning
    ]
    assert [p["match"] for p in result.packs] == ["name", "meaning", "inside", "inside"] and result.total == 4


def test_previews_are_found_as_the_organizer_pairs_them(tmp_path):
    root = tmp_path / "lib"
    _zip(root / "02_3D/Props/hong kong-street.zip", ["street/sign.fbx"])
    Image.new("RGB", (8, 8)).save(root / "02_3D/Props/Hong_Kong Street.png")  # other case and separators
    _zip(root / "02_3D/Props/Megapack 4.26.zip", ["mega/a.fbx"])
    Image.new("RGB", (8, 8)).save(root / "02_3D/Props/Megapack.jpg")  # the preview's name is a prefix
    _zip(root / "02_3D/PropsX/Other sign.zip", ["sign.fbx"])
    conn = connect(tmp_path / "x.db")
    scan_root(conn, "art", root)
    index_archives(conn, "art", root)

    found = {p["name"]: p for p in packs.search_packs(conn, "fbx", category="02_3D/Props").packs}

    assert set(found) == {"hong kong-street.zip", "Megapack 4.26.zip"}  # not 02_3D/PropsX
    assert found["hong kong-street.zip"]["files"] == 2 and "thumb" in found["hong kong-street.zip"]["links"]
    assert found["Megapack 4.26.zip"]["files"] == 2
    assert packs.search_packs(conn, "zip").packs[0]["match"] == "inside"  # ".zip" is not the name
    conn.close()


def test_the_picture_beside_an_archive_beats_its_sheet(tmp_path):
    root = tmp_path / "lib"
    _zip(root / "02_3D/Animations/Adel Poses.zip", ["Content/People/a.png", "Content/People/b.png"])
    Image.new("RGB", (8, 8)).save(root / "02_3D/Animations/Adel Poses.jpg")
    conn = connect(tmp_path / "x.db")
    scan_root(conn, "art", root)
    index_archives(conn, "art", root)
    ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM files")}
    conn.execute("UPDATE archives SET preview_state = 1")  # its sheet is built

    (pack,) = packs.search_packs(conn, "").packs
    conn.close()

    assert pack["links"]["thumb"] == f"/api/files/{ids['Adel Poses.jpg']}/thumb"
    assert pack["links"]["detail"] == f"/api/agent/files/{ids['Adel Poses.zip']}"


def test_the_agent_endpoint_lists_packs(lib):
    _, settings = lib
    client = TestClient(create_app(settings))

    body = client.get("/api/agent/packs", params={"q": "steam", "limit": 2}).json()

    assert body["total"] == 3 and body["mode"] == "text" and len(body["packs"]) == 2
    assert body["packs"][0]["name"] == "SteamPunk City - 蒸汽朋克城市"


def test_no_words_lists_every_pack_by_path(lib):
    """The pack page with an empty search box browses the packs, not loose files."""
    conn, _ = lib

    result = packs.search_packs(conn, "  ")

    assert _paths(result) == [
        "art:/01_2D/Environments/Dungeon - 地牢瓦片.zip",
        f"art:/{ROBOTS}",
        "art:/02_3D/Environments/SteamPunk City - 蒸汽朋克城市",
        "art:/02_3D/Props/Gear Props - 齿轮道具.zip",
    ]  # by category and name; nothing set aside
    assert result.total == 4 and all(p["match"] == "all" and p["hits"] == [] for p in result.packs)
    assert result.packs[1]["files"] == 12
    assert _paths(packs.search_packs(conn, "", category="02_3D/Props")) == ["art:/02_3D/Props/Gear Props - 齿轮道具.zip"]


def test_browsing_ignores_case(lib):
    conn, settings = lib
    root = settings.roots["art"]
    _zip(root / "02_3D/Props/anvil - 铁砧.zip", ["anvil.fbx"])
    _zip(root / "02_3D/Props/zebra - 斑马.zip", ["zebra.fbx"])
    scan_root(conn, "art", root)

    names = [p["name"] for p in packs.search_packs(conn, "", category="02_3D/Props").packs]

    assert names == ["anvil - 铁砧.zip", "Gear Props - 齿轮道具.zip", "zebra - 斑马.zip"]


def test_the_agent_endpoint_browses_without_words(lib):
    _, settings = lib
    client = TestClient(create_app(settings))

    body = client.get("/api/agent/packs", params={"limit": 2, "offset": 2}).json()

    assert body["total"] == 4 and body["mode"] == "text" and len(body["packs"]) == 2
    assert body["packs"][0]["name"] == "SteamPunk City - 蒸汽朋克城市"


def test_a_folder_holding_one_archive_shows_and_opens_that_archive(lib):
    """588 live folders hold just one archive: the card shows its sheet, a click opens it."""
    conn, settings = lib
    root = settings.roots["art"]
    _zip(root / "01_2D/UI/Spell Icons - 法术图标/150FantasyIcons.zip", ["icons/fire.png", "icons/ice.png"])
    _write(root / "01_2D/UI/Spell Icons - 法术图标/More.url", b"ad")
    scan_root(conn, "art", root)
    index_archives(conn, "art", root)
    zid = conn.execute("SELECT id FROM files WHERE name = '150FantasyIcons.zip'").fetchone()[0]
    conn.execute("UPDATE archives SET preview_state = 1 WHERE file_id = ?", (zid,))  # its sheet is built
    conn.commit()

    pack = packs.search_packs(conn, "法术图标").packs[0]

    assert pack["kind"] == "folder" and pack["id"] == zid  # opens as the archive
    assert pack["links"]["thumb"] == f"/api/files/{zid}/thumb" and pack["links"]["detail"] == f"/api/agent/files/{zid}"
    city = packs.search_packs(conn, "蒸汽朋克").packs[0]
    assert city["id"] is None and "detail" not in city["links"]  # a real folder stays a folder


DUNGEON = "01_2D/Environments/Dungeon - 地牢瓦片.zip"


def _tag(conn):
    save_tags(conn, "art", DUNGEON, Tags("俯视", "像素", ("地牢",)), "m")
    save_tags(conn, "art", ROBOTS, Tags("第三人称", "卡通", ()), "m")


def test_packs_filter_by_view_and_style(lib):
    conn, _ = lib
    _tag(conn)

    assert _paths(packs.search_packs(conn, "", view="俯视")) == [f"art:/{DUNGEON}"]
    assert _paths(packs.search_packs(conn, "", style="卡通")) == [f"art:/{ROBOTS}"]
    assert _paths(packs.search_packs(conn, "steam", style="卡通")) == [f"art:/{ROBOTS}"]  # words and a tag
    assert packs.search_packs(conn, "", view="俯视", style="卡通").total == 0  # both must fit


def test_facets_count_packs_by_folder_and_tag(lib):
    conn, settings = lib
    _tag(conn)

    facets = TestClient(create_app(settings)).get("/api/packs/facets").json()

    assert {"path": "02_3D", "count": 3} in facets["categories"]
    assert {"path": "02_3D/Props", "count": 1} in facets["categories"]
    assert [c["path"] for c in facets["categories"]][:2] == ["01_2D", "01_2D/Environments"]  # a tree, in order
    assert facets["views"] == [{"value": "俯视", "count": 1}, {"value": "第三人称", "count": 1}]
    assert facets["styles"] == [{"value": "卡通", "count": 1}, {"value": "像素", "count": 1}]  # most first, then as listed
    assert facets["tagged"] == 2


def test_the_agent_endpoint_filters_by_tag(lib):
    conn, settings = lib
    _tag(conn)

    body = TestClient(create_app(settings)).get("/api/agent/packs", params={"view": "俯视"}).json()

    assert [p["name"] for p in body["packs"]] == ["Dungeon - 地牢瓦片.zip"]


def test_newest_first_lists_the_packs_added_last_first(lib):
    """Sorting by when packs came in: a new pack leads, though by path it would come last."""
    conn, settings = lib
    root = settings.roots["art"]
    _zip(root / "02_3D/Props/zebra - 斑马.zip", ["zebra.fbx"])
    scan_root(conn, "art", root)

    newest = packs.search_packs(conn, "", sort="new")
    found = packs.search_packs(conn, "steam", sort="new")

    assert newest.packs[0]["name"] == "zebra - 斑马.zip" and newest.total == 5
    assert _paths(packs.search_packs(conn, ""))[-1] == "art:/02_3D/Props/zebra - 斑马.zip"
    assert found.total == 3  # still only the packs that match


def test_the_agent_endpoint_sorts_newest_first(lib):
    conn, settings = lib
    root = settings.roots["art"]
    _zip(root / "01_2D/Environments/Zz - 新.zip", ["a.png"])
    scan_root(conn, "art", root)
    client = TestClient(create_app(settings))

    body = client.get("/api/agent/packs", params={"sort": "new", "limit": 1}).json()
    bad = client.get("/api/agent/packs", params={"sort": "nope"})

    assert body["packs"][0]["name"] == "Zz - 新.zip"
    assert bad.status_code == 422


def test_a_folder_of_drawings_takes_one_as_its_cover(tmp_path):
    root = tmp_path / "lib"
    icons = root / "01_2D/UI/Icons - 图标"
    _write(icons / "a.svg", b"<svg/>")
    _write(icons / "readme.txt")
    shots = root / "01_2D/UI/Shots - 截图"
    _write(shots / "b.svg", b"<svg/>")
    Image.new("RGB", (8, 8)).save(shots / "z.png")
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")
    conn = connect(settings.db_path)
    scan_root(conn, "art", root)
    ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM files")}

    found = {p["name"]: p["links"].get("thumb") for p in packs.search_packs(conn, "").packs}
    conn.close()

    assert found["Icons - 图标"] == f"/api/files/{ids['a.svg']}/thumb"
    assert found["Shots - 截图"] == f"/api/files/{ids['z.png']}/thumb"  # a real picture comes first


def test_a_folder_of_uassets_gets_a_grid_of_their_thumbnails_meshes_first(tmp_path):
    """BumpingPub: an unpacked UE project, 299 .uasset and no picture; their editor
    thumbnails are the only pictures. One of a kind (Bag_01..Bag_02 give one bag), meshes
    before materials, a material kept in the Meshes folder last of the meshes."""
    root = tmp_path / "lib"
    pub = root / "02_3D/Environments/Pub - 酒馆/Content/Pub"
    for name in ("Materials/M_Base.uasset", "Meshes/BasicMaterial.uasset", "Meshes/Chair_01.uasset",
                 "Meshes/Bag_01.uasset", "Meshes/Bag_02.uasset", "Textures/T_Wood_D.uasset", "Maps/Pub.umap"):
        _write(pub / name)
    lone = root / "02_3D/Props/Barrel - 木桶/Barrel.uasset"
    _write(lone)
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")
    conn = connect(settings.db_path)
    scan_root(conn, "art", root)
    ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM files")}

    found = {p["name"]: p["links"].get("thumb") for p in packs.search_packs(conn, "").packs}
    members = [r["name"] for r in pack_grid.members(conn, "art", "02_3D/Environments/Pub - 酒馆")]
    conn.close()

    assert found["Pub - 酒馆"].startswith("/api/packs/grid?root=art&path=02_3D%2FEnvironments%2FPub%20-%20")
    # Meshes, then the rest by path: a material in the Meshes folder no longer leads.
    assert members == ["Bag_01.uasset", "Chair_01.uasset", "M_Base.uasset", "BasicMaterial.uasset", "T_Wood_D.uasset"]
    assert found["Barrel - 木桶"] == f"/api/files/{ids['Barrel.uasset']}/thumb"  # one: no grid


def test_a_folder_names_its_cover_with_preview_or_cover(tmp_path):
    root = tmp_path / "lib"
    for folder, names in {
        "02_3D/Kit - 套件": ("Models/a.png", "Preview.png"),
        "02_3D/Market - 商城": ("Market/Cover.jpg", "Market/Textures/t.png", "Market/a.png"),
        "02_3D/Items - 物件": ("A/preview.png", "B/preview.png", "A/a.png"),  # each item's own
        "02_3D/Deep - 深层": ("X/Y/preview.png", "X/a.png"),
    }.items():
        for name in names:
            (root / folder / name).parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (8, 8)).save(root / folder / name)
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")
    conn = connect(settings.db_path)
    scan_root(conn, "art", root)
    ids = {r["rel_path"].split("/", 2)[2]: r["id"] for r in conn.execute("SELECT id, rel_path FROM files")}

    found = {p["name"]: p["links"].get("thumb") for p in packs.search_packs(conn, "").packs}
    conn.close()

    assert found["Kit - 套件"] == f"/api/files/{ids['Preview.png']}/thumb"
    assert found["Market - 商城"] == f"/api/files/{ids['Market/Cover.jpg']}/thumb"
    assert found["Items - 物件"] == f"/api/files/{ids['A/a.png']}/thumb"  # first by path, as before
    assert found["Deep - 深层"] == f"/api/files/{ids['X/Y/preview.png']}/thumb"
