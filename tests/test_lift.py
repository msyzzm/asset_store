"""Taking the one archive out of an archive that only wraps it (plus ad links, a picture)."""
import os
import subprocess

import pytest

from assetindex import archive_passwords, lift, move_job, unpack
from assetindex.config import Settings
from assetindex.db import connect


def fake_move(src, dst, is_dir):
    os.replace(src, dst)


class Fake7zz:
    """7zz over made-up archives: name -> {member: bytes}."""

    def __init__(self, archives, password=None):
        self.archives = archives
        self.password = password  # names list without it, as in a RAR whose headers are not locked
        self.tried = []

    def __call__(self, args):
        src = next(a for a in args if a.lower().endswith((".zip", ".7z", ".rar")))
        files = self.archives[src.replace("\\", "/").rpartition("/")[2]]
        if args[0] == "l":
            blocks = "\n\n".join(f"Path = {p}\nSize = {len(d)}\nAttributes = A" for p, d in files.items())
            return subprocess.CompletedProcess(args, 0, f"\n----------\n{blocks}\n".encode(), b"")
        given = next(a[2:] for a in args if a.startswith("-p"))
        self.tried.append(given)
        if self.password is not None and given != self.password:
            return subprocess.CompletedProcess(args, 2, b"", b"ERROR: CRC Failed in encrypted file. Wrong password?")
        out = next(a[2:] for a in args if a.startswith("-o"))
        wanted = args[args.index(src) + 1:]  # like 7zz: only the members named after the archive
        for member, data in files.items():
            if wanted and member not in wanted:
                continue
            target = os.path.join(out, member if args[0] == "x" else os.path.basename(member))  # "e": no folders
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as f:
                f.write(data)
        return subprocess.CompletedProcess(args, 0, b"Everything is Ok", b"")


OUTER = "C/Fight - 格斗.7z"
INNER = b"PK" + b"z" * 100


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = tmp_path / "lib"
    (root / "C").mkdir(parents=True)
    (root / OUTER).write_bytes(b"7z outer")
    monkeypatch.setattr(unpack.verify, "sevenzip", lambda: "7zz")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Fight - 格斗.7z": {
        "Fight/Fight.zip": INNER, "More.url": b"ad", "Unity3d快捷搜索.url": b"ad", "Fight/cover.png": b"png",
    }}))
    return root


def test_the_inner_archive_takes_the_outer_name_and_the_outer_goes_aside(lib):
    new = lift.lift_one(lib, OUTER, None, [], move=fake_move)

    assert new == "C/Fight - 格斗.zip"
    assert (lib / new).read_bytes() == INNER
    assert (lib / "C/Fight - 格斗.png").read_bytes() == b"png"  # its picture is the cover
    assert sorted(os.listdir(lib / "C")) == ["Fight - 格斗.png", "Fight - 格斗.zip"]  # no ad links, no scratch
    assert os.listdir(lib / "_待删除") == ["Fight - 格斗.7z"]


def test_a_cover_already_beside_it_is_kept(lib):
    (lib / "C/Fight - 格斗.jpg").write_bytes(b"jpg")

    lift.lift_one(lib, OUTER, None, ["C/Fight - 格斗.jpg"], move=fake_move)

    assert sorted(os.listdir(lib / "C")) == ["Fight - 格斗.jpg", "Fight - 格斗.zip"]


def test_same_name_and_kind_inside_still_works(lib, monkeypatch):
    (lib / "C/Brush.zip").write_bytes(b"outer zip")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Brush.zip": {"Brush/Brush.zip": INNER}}))

    assert lift.lift_one(lib, "C/Brush.zip", None, [], move=fake_move) == "C/Brush.zip"
    assert (lib / "C/Brush.zip").read_bytes() == INNER and (lib / "_待删除/Brush.zip").read_bytes() == b"outer zip"


@pytest.mark.parametrize("members", [
    {"a.zip": INNER, "model.fbx": b"fbx"},
    {"a.zip": INNER, "b.zip": INNER, "model.fbx": b"fbx"},
    {"model.fbx": b"fbx"},
])
def test_anything_more_than_a_wrapper_is_left_alone(lib, monkeypatch, members):
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Fight - 格斗.7z": members}))

    with pytest.raises(lift.LiftError, match="不是只套了压缩包"):
        lift.lift_one(lib, OUTER, None, [], move=fake_move)
    assert os.listdir(lib / "C") == ["Fight - 格斗.7z"] and not (lib / "_待删除").exists()


def test_a_name_taken_by_another_file_is_refused(lib):
    (lib / "C/Fight - 格斗.zip").write_bytes(b"other")

    with pytest.raises(lift.LiftError, match="已经有了"):
        lift.lift_one(lib, OUTER, None, [], move=fake_move)
    assert (lib / "C/Fight - 格斗.zip").read_bytes() == b"other" and (lib / OUTER).exists()


def test_a_failed_extraction_changes_nothing(lib, monkeypatch):
    def broken(args):
        if args[0] == "l":
            return Fake7zz({"Fight - 格斗.7z": {"Fight/Fight.zip": INNER}})(args)
        return subprocess.CompletedProcess(args, 2, b"", b"ERROR: Data Error")

    monkeypatch.setattr(unpack, "run_7zz", broken)

    with pytest.raises(lift.LiftError):
        lift.lift_one(lib, OUTER, None, [], move=fake_move)
    assert os.listdir(lib / "C") == ["Fight - 格斗.7z"]


def test_an_upper_case_suffix_is_the_same_name(lib, monkeypatch):
    (lib / "C/Brush.ZIP").write_bytes(b"outer zip")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Brush.ZIP": {"Brush/Brush.zip": INNER}}))

    assert lift.lift_one(lib, "C/Brush.ZIP", None, [], move=fake_move) == "C/Brush.ZIP"
    assert (lib / "C/Brush.ZIP").read_bytes() == INNER


def failing_on(call):
    """A move that fails on its `call`-th use."""
    calls = []

    def move(src, dst, is_dir):
        calls.append(dst)
        if len(calls) == call:
            raise OSError("storage gone")
        os.replace(src, dst)
    return move


def test_a_failed_move_of_the_inner_archive_leaves_the_outer_in_place(lib):
    with pytest.raises(lift.LiftError) as err:
        lift.lift_one(lib, OUTER, None, [], move=failing_on(1))

    assert not isinstance(err.value, lift.LiftHalfDone)
    assert os.listdir(lib / "C") == ["Fight - 格斗.7z"]  # nothing changed, no scratch left


def test_a_failed_move_of_the_outer_says_the_inner_is_in(lib):
    with pytest.raises(lift.LiftHalfDone, match="外层没能移进待删除"):
        lift.lift_one(lib, OUTER, None, [], move=failing_on(2))

    assert sorted(os.listdir(lib / "C")) == ["Fight - 格斗.7z", "Fight - 格斗.zip"]


def test_same_name_puts_the_outer_back_if_the_inner_will_not_go_in(lib, monkeypatch):
    (lib / "C/Brush.zip").write_bytes(b"outer zip")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Brush.zip": {"Brush/Brush.zip": INNER}}))

    with pytest.raises(lift.LiftError, match="外层已还原"):
        lift.lift_one(lib, "C/Brush.zip", None, [], move=failing_on(2))
    assert (lib / "C/Brush.zip").read_bytes() == b"outer zip"


def test_a_cover_that_will_not_move_does_not_undo_the_lift(lib):
    assert lift.lift_one(lib, OUTER, None, [], move=failing_on(3)) == "C/Fight - 格斗.zip"
    assert sorted(os.listdir(lib / "C")) == ["Fight - 格斗.zip"]


LOCKED = {"Fight - 格斗.7z": {"Fight/Fight.zip": INNER, "Fight/cover.png": b"png"}}


def test_a_saved_password_opens_a_locked_wrapper(lib, monkeypatch):
    seven = Fake7zz(LOCKED, password="pack-pw")
    monkeypatch.setattr(unpack, "run_7zz", seven)

    new = lift.lift_one(lib, OUTER, None, [], move=fake_move, known=("wrong", "pack-pw", "later"))

    assert new == "C/Fight - 格斗.zip" and (lib / new).read_bytes() == INNER
    assert seven.tried == [lift.NO_PASSWORD, "wrong", "pack-pw"]  # stops at the one that works
    assert sorted(os.listdir(lib / "C")) == ["Fight - 格斗.png", "Fight - 格斗.zip"]  # no scratch left


def test_when_no_saved_password_fits_nothing_changes(lib, monkeypatch):
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz(LOCKED, password="pack-pw"))

    with pytest.raises(lift.LiftError, match="密码") as err:
        lift.lift_one(lib, OUTER, None, [], move=fake_move, known=("wrong",))
    assert "wrong" not in str(err.value)
    assert os.listdir(lib / "C") == ["Fight - 格斗.7z"] and not (lib / "_待删除").exists()


def test_a_given_password_is_the_only_one_tried(lib, monkeypatch):
    seven = Fake7zz(LOCKED, password="pack-pw")
    monkeypatch.setattr(unpack, "run_7zz", seven)

    with pytest.raises(lift.LiftError):
        lift.lift_one(lib, OUTER, "typo", [], move=fake_move, known=("pack-pw",))
    assert seven.tried == ["typo"]


def test_the_job_tries_the_saved_passwords(lib, tmp_path, monkeypatch):
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz(LOCKED, password="pack-pw"))
    settings = Settings(roots={"lib": lib}, data_dir=tmp_path / "data")
    archive_passwords.save(settings.data_dir, ("pack-pw",))
    conn = connect(settings.db_path)

    done = move_job.run(conn, settings, {"action": "lift", "root": "lib", "paths": [OUTER]}, move=fake_move)

    assert done.moved == 1 and not done.problems and (lib / "C/Fight - 格斗.zip").exists()
    conn.close()


BUNDLE = "C/Bundle 100565.rar"
BUNDLED = {
    "100565/IM1_Lianna.zip": INNER, "100565/IM1_Lianna.jpg": b"jpg1",
    "100565/IM2_Remy.zip": INNER + b"2", "100565/IM2_Remy.jpg": b"jpg2",
    "100565/ad.url": b"ad",
}


def test_a_bundle_of_archives_opens_into_a_folder_of_its_name(lib, monkeypatch):
    (lib / BUNDLE).write_bytes(b"rar outer")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Bundle 100565.rar": BUNDLED}))

    new = lift.lift_one(lib, BUNDLE, None, [], move=fake_move)

    assert new == "C/Bundle 100565"
    assert sorted(os.listdir(lib / new)) == ["IM1_Lianna.jpg", "IM1_Lianna.zip", "IM2_Remy.jpg", "IM2_Remy.zip"]
    assert (lib / new / "IM2_Remy.zip").read_bytes() == INNER + b"2"  # no links, no inner folder
    assert os.listdir(lib / "_待删除") == ["Bundle 100565.rar"]
    assert sorted(os.listdir(lib / "C")) == ["Bundle 100565", "Fight - 格斗.7z"]  # no scratch left


def test_a_locked_bundle_opens_with_a_saved_password(lib, monkeypatch):
    (lib / BUNDLE).write_bytes(b"rar outer")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Bundle 100565.rar": BUNDLED}, password="pack-pw"))

    assert lift.lift_one(lib, BUNDLE, None, [], move=fake_move, known=("pack-pw",)) == "C/Bundle 100565"
    assert len(os.listdir(lib / "C/Bundle 100565")) == 4


def test_a_bundle_whose_files_share_a_name_is_left_alone(lib, monkeypatch):
    (lib / BUNDLE).write_bytes(b"rar outer")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Bundle 100565.rar": {"a/x.zip": INNER, "b/X.zip": INNER}}))

    with pytest.raises(lift.LiftError, match="同名"):
        lift.lift_one(lib, BUNDLE, None, [], move=fake_move)
    assert (lib / BUNDLE).exists() and not (lib / "_待删除").exists()


def test_a_bundle_folder_name_already_taken_is_refused(lib, monkeypatch):
    (lib / BUNDLE).write_bytes(b"rar outer")
    (lib / "C/Bundle 100565").mkdir()
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Bundle 100565.rar": BUNDLED}))

    with pytest.raises(lift.LiftError, match="已经有了"):
        lift.lift_one(lib, BUNDLE, None, [], move=fake_move)
    assert os.listdir(lib / "C/Bundle 100565") == [] and (lib / BUNDLE).exists()


PRODUCT = "C/Hoodie.rar"
PRODUCT_FILES = {"104311/Hoodie_156859.zip": INNER, "104311/Templates_156861.zip": INNER + b"t", "104311/a.url": b"ad"}


def test_the_cover_beside_a_product_goes_into_its_folder_as_preview(lib, monkeypatch):
    (lib / PRODUCT).write_bytes(b"rar outer")
    (lib / "C/Hoodie.jpg").write_bytes(b"cover")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Hoodie.rar": PRODUCT_FILES}))

    assert lift.lift_one(lib, PRODUCT, None, ["C/Hoodie.jpg"], move=fake_move) == "C/Hoodie"
    assert sorted(os.listdir(lib / "C/Hoodie")) == ["Hoodie_156859.zip", "Preview.jpg", "Templates_156861.zip"]
    assert (lib / "C/Hoodie/Preview.jpg").read_bytes() == b"cover" and not (lib / "C/Hoodie.jpg").exists()


def test_the_cover_beside_a_bundle_of_products_goes_aside(lib, monkeypatch):
    """Each product there has its own picture; one more would be a pack of its own."""
    (lib / BUNDLE).write_bytes(b"rar outer")
    (lib / "C/Bundle 100565.jpg").write_bytes(b"cover")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Bundle 100565.rar": BUNDLED}))

    lift.lift_one(lib, BUNDLE, None, ["C/Bundle 100565.jpg"], move=fake_move)

    assert len(os.listdir(lib / "C/Bundle 100565")) == 4
    assert sorted(os.listdir(lib / "_待删除")) == ["Bundle 100565.jpg", "Bundle 100565.rar"]


def _opened(lib, name, files):
    folder = lib / "C" / name
    folder.mkdir()
    for file in files:
        (folder / file).write_bytes(b"x")
    (lib / "C" / f"{name}.jpg").write_bytes(b"cover")


def test_a_cover_left_beside_an_opened_product_is_taken_in(lib):
    _opened(lib, "RO158958", ["Sylph.zip", "Templates.zip"])

    assert lift.lift_one(lib, "C/RO158958.jpg", None, [], move=fake_move) == "C/RO158958/Preview.jpg"
    assert (lib / "C/RO158958/Preview.jpg").read_bytes() == b"cover" and not (lib / "C/RO158958.jpg").exists()


def test_a_cover_left_beside_an_opened_bundle_goes_aside(lib):
    _opened(lib, "100565", ["Lianna.zip", "Lianna.jpg", "Remy.zip", "Remy.jpg"])

    assert lift.lift_one(lib, "C/100565.jpg", None, [], move=fake_move) == "_待删除/100565.jpg"
    assert sorted(os.listdir(lib / "C/100565")) == ["Lianna.jpg", "Lianna.zip", "Remy.jpg", "Remy.zip"]


def test_a_folder_with_a_preview_already_keeps_it(lib):
    _opened(lib, "Pack", ["Prod.zip", "Preview.png"])

    assert lift.lift_one(lib, "C/Pack.jpg", None, [], move=fake_move) == "_待删除/Pack.jpg"
    assert (lib / "C/Pack/Preview.png").read_bytes() == b"x"


def test_a_picture_with_no_folder_of_its_name_is_left_alone(lib):
    (lib / "C/Lonely.jpg").write_bytes(b"cover")

    with pytest.raises(lift.LiftError, match="同名的文件夹"):
        lift.lift_one(lib, "C/Lonely.jpg", None, [], move=fake_move)
    assert (lib / "C/Lonely.jpg").exists()


def test_a_bundle_whose_outer_will_not_go_aside_says_the_folder_is_in(lib, monkeypatch):
    (lib / BUNDLE).write_bytes(b"rar outer")
    monkeypatch.setattr(unpack, "run_7zz", Fake7zz({"Bundle 100565.rar": BUNDLED}))

    with pytest.raises(lift.LiftHalfDone, match="外层没能移进待删除"):
        lift.lift_one(lib, BUNDLE, None, [], move=failing_on(2))
    assert len(os.listdir(lib / "C/Bundle 100565")) == 4 and (lib / BUNDLE).exists()


def test_the_job_lifts_each_path_and_asks_for_a_scan(lib, tmp_path):
    settings = Settings(roots={"lib": lib}, data_dir=tmp_path / "data")
    conn = connect(settings.db_path)
    request = {"action": "lift", "root": "lib", "paths": [OUTER, "C/Gone.7z"]}

    assert move_job.parse(request, settings) == ("lift", "lib", None)
    done = move_job.run(conn, settings, request, move=fake_move)

    assert done.moved == 1 and done.total == 2 and (lib / "C/Fight - 格斗.zip").exists()
    assert done.problems[0]["path"] == "C/Gone.7z"
    assert (settings.data_dir / "scan.request").exists()
    with pytest.raises(ValueError):
        move_job.parse({"action": "lift", "root": "lib"}, settings)
    conn.close()
