"""Covers sent for archive packs that came with none: listed, then written beside the
archive under its name, so the pack shows it."""
import io
import zipfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from assetindex.archive_index import index_archives
from assetindex.config import Settings
from assetindex.db import connect
from assetindex.scanner import scan_root
from assetindex.web import create_app

POSES = "02_3D/Animations"
IDED = "RH24032201 Delicate Standing Pose Pack.zip"
HEADERS = {"X-Requested-With": "test"}


def _zip(path, members):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name in members:
            z.writestr(name, b"data")


def _png(size=(40, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (0, 200, 0)).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def app(tmp_path):
    root = tmp_path / "lib"
    _zip(root / POSES / "Bare Poses.zip", ["People/Genesis 8 Female/Poses/p1.duf", "People/p1.duf.png"])
    _zip(root / POSES / "Paired Poses.zip", ["People/p.duf"])
    Image.new("RGB", (8, 8)).save(root / POSES / "Paired Poses.jpg")
    _zip(root / POSES / "Store Poses.zip", ["Content/Runtime/Support/DAZ_3D_1_Store.jpg", "Content/People/p.duf"])
    _zip(root / POSES / "Kit.zip", ["Kit/model.fbx"])  # no engine
    _zip(root / POSES / "RH24032201 Delicate Standing Pose Pack.zip", ["People/Genesis 8 Female/Poses/d1.duf"])
    _zip(root / "_待删除/Old Poses.zip", ["People/p.duf"])
    settings = Settings(roots={"art": root}, data_dir=tmp_path / "data")
    conn = connect(settings.db_path)
    scan_root(conn, "art", root)
    index_archives(conn, "art", root)
    conn.close()
    with TestClient(create_app(settings)) as client:
        yield client, root


def _uncovered(client, **params):
    return [p["path"] for p in client.get("/api/agent/uncovered", params=params).json()["packs"]]


def test_packs_with_no_cover_beside_or_inside_are_listed(app):
    client, _ = app

    assert _uncovered(client, engine="daz") == [f"{POSES}/Bare Poses.zip", f"{POSES}/{IDED}"]
    assert _uncovered(client) == [f"{POSES}/Bare Poses.zip", f"{POSES}/Kit.zip", f"{POSES}/{IDED}"]


def test_a_cover_sent_lands_beside_the_archive_and_becomes_its_cover(app):
    client, root = app
    path = f"{POSES}/Bare Poses.zip"

    resp = client.put("/api/packs/cover", params={"path": path}, content=_png(), headers=HEADERS)

    assert resp.status_code == 200 and resp.json()["cover"] == f"{POSES}/Bare Poses.png"
    assert (root / POSES / "Bare Poses.png").read_bytes() == _png()
    assert not list((root / "_下载/.partial").iterdir())  # nothing left staged
    assert _uncovered(client, engine="daz") == [f"{POSES}/{IDED}"]
    pack = next(p for p in client.get("/api/agent/packs").json()["packs"] if p["name"] == "Bare Poses.zip")
    assert pack["files"] == 2
    thumb = client.get(pack["links"]["thumb"])
    assert thumb.status_code == 200 and thumb.headers["content-type"].startswith("image/")


def test_a_pack_with_a_cover_is_never_given_another(app):
    client, root = app
    for path in (f"{POSES}/Paired Poses.zip", f"{POSES}/Store Poses.zip"):
        resp = client.put("/api/packs/cover", params={"path": path}, content=_png(), headers=HEADERS)
        assert resp.status_code == 409
    assert not (root / POSES / "Paired Poses.png").exists() and not (root / POSES / "Store Poses.png").exists()


@pytest.mark.parametrize(("path", "body", "status"), [
    (f"{POSES}/Bare Poses.zip", b"not a picture", 422),
    (f"{POSES}/Nothing.zip", None, 404),
    ("_待删除/Old Poses.zip", None, 409),
    ("../escape.zip", None, 404),
])
def test_bad_covers_are_refused_and_nothing_is_written(app, path, body, status):
    client, root = app

    resp = client.put("/api/packs/cover", params={"path": path}, content=body or _png(), headers=HEADERS)

    assert resp.status_code == status
    assert not (root / POSES / "Bare Poses.png").exists()


def test_a_wrong_cover_is_taken_back_into_the_trash(app):
    client, root = app
    path = f"{POSES}/Bare Poses.zip"
    client.put("/api/packs/cover", params={"path": path}, content=_png(), headers=HEADERS)

    resp = client.delete("/api/packs/cover", params={"path": path}, headers=HEADERS)

    assert resp.status_code == 200 and resp.json()["moved_to"] == "_待删除/Bare Poses.png"
    assert not (root / POSES / "Bare Poses.png").exists() and (root / "_待删除/Bare Poses.png").exists()
    assert _uncovered(client, engine="daz") == [f"{POSES}/Bare Poses.zip", f"{POSES}/{IDED}"]  # it can be sent again
    again = client.put("/api/packs/cover", params={"path": path}, content=_png(), headers=HEADERS)
    assert again.status_code == 200


def test_only_a_picture_of_the_archives_own_name_is_taken_back(app):
    client, root = app

    for path in (f"{POSES}/Bare Poses.zip", f"{POSES}/Kit.zip", f"{POSES}/Nothing.zip"):
        assert client.delete("/api/packs/cover", params={"path": path}, headers=HEADERS).status_code == 404
    taken = client.delete("/api/packs/cover", params={"path": f"{POSES}/Paired Poses.zip"}, headers=HEADERS)
    assert taken.status_code == 200  # a paired picture of the same name is one too
    assert client.delete("/api/packs/cover", params={"path": f"{POSES}/Bare Poses.zip"}).status_code == 403


def test_sending_a_cover_needs_the_page_header(app):
    client, _ = app

    resp = client.put("/api/packs/cover", params={"path": f"{POSES}/Bare Poses.zip"}, content=_png())

    assert resp.status_code == 403


def _find(client, q):
    return {i["path"].rsplit("/", 1)[-1]: i for i in client.get("/api/agent/search", params={"q": q, "mode": "text"}).json()["items"]}


def test_a_product_id_in_a_file_name_is_indexed_and_found(app):
    client, _ = app

    assert _find(client, "RH24032201")[IDED]["product_id"] == "RH24032201"
    assert _find(client, "Bare Poses")["Bare Poses.zip"]["product_id"] is None


def test_a_product_id_sent_for_a_renamed_pack_makes_it_found(app):
    client, _ = app
    path = f"{POSES}/Bare Poses.zip"  # its name lost the id when it was renamed

    resp = client.put("/api/packs/product-id", params={"path": path, "product_id": "RT58588"}, headers=HEADERS)

    assert resp.status_code == 200 and resp.json()["product_id"] == "RT58588"
    assert _find(client, "RT58588")["Bare Poses.zip"]["product_id"] == "RT58588"


@pytest.mark.parametrize("bad", ["1234", "Vol 3", "rh", "RT58588x y", "pack"])
def test_what_is_no_product_id_is_refused(app, bad):
    client, _ = app

    resp = client.put("/api/packs/product-id", params={"path": f"{POSES}/Bare Poses.zip", "product_id": bad}, headers=HEADERS)

    assert resp.status_code == 422
    assert _find(client, "Bare Poses")["Bare Poses.zip"]["product_id"] is None


def test_a_bare_daz_sku_is_a_valid_product_id(app):
    client, _ = app

    resp = client.put("/api/packs/product-id", params={"path": f"{POSES}/Bare Poses.zip", "product_id": "85366"},
                      headers=HEADERS)

    assert resp.status_code == 200 and resp.json()["product_id"] == "85366"
    assert _find(client, "85366")["Bare Poses.zip"]["product_id"] == "85366"


def test_a_rescan_keeps_a_product_id_set_by_hand(app):
    client, root = app
    path = f"{POSES}/Bare Poses.zip"
    client.put("/api/packs/product-id", params={"path": path, "product_id": "RT58588"}, headers=HEADERS)
    conn = connect(Settings(roots={"art": root}, data_dir=root.parent / "data").db_path)
    scan_root(conn, "art", root)  # the name has no id: the one set by hand stays
    conn.close()

    assert _find(client, "RT58588")["Bare Poses.zip"]["product_id"] == "RT58588"
