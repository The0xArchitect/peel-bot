import io
import json
import zipfile

import pytest
from PIL import Image

from fixtures import make_static
from peel_bot.pack import Group, TooFewStickers, build, pack_id, pack_titles, plan


def sizes(moving):
    return [(g.animated, len(g.members)) for g in plan(moving)]


@pytest.mark.parametrize("count", [0, 1, 2])
def test_too_few(count):
    with pytest.raises(TooFewStickers):
        plan([True] * count)


@pytest.mark.parametrize("count, expected", [
    (3, [3]), (30, [30]), (31, [28, 3]), (32, [29, 3]), (33, [30, 3]), (61, [30, 28, 3]), (120, [30] * 4),
])
def test_split_sizes(count, expected):
    assert sizes([True] * count) == [(True, n) for n in expected]


@pytest.mark.parametrize("moving, expected", [
    ([True] * 5 + [False] * 4, [(True, 5), (False, 4)]),
    ([True] * 5 + [False] * 2, [(True, 7)]),           # too few statics: all join
    ([True] + [False] * 10, [(True, 3), (False, 8)]),  # borrow just enough statics
    ([True] + [False] * 4, [(True, 5)]),               # borrowing would leave too few
    ([True, False, False], [(True, 3)]),
])
def test_mixed(moving, expected):
    assert sizes(moving) == expected


def test_every_combination_is_valid_and_loses_nothing():
    for animated in range(70):
        for static in range(70):
            if animated + static < 3:
                continue
            groups = plan([True] * animated + [False] * static)
            assert all(3 <= len(g.members) <= 30 for g in groups)
            assert sorted(i for g in groups for i in g.members) == list(range(animated + static))
            assert all(i >= animated for g in groups if not g.animated for i in g.members)


def test_ids_are_stable_distinct_and_legal():
    a, s = Group(True, []), Group(False, [])
    assert pack_id("Cats_by_bot", a, 1) == pack_id("Cats_by_bot", a, 1) == "Cats_by_bot.a1"
    assert len({pack_id("Cats", a, 1), pack_id("Cats", a, 2), pack_id("Cats", s, 1)}) == 3
    assert pack_id("mine-кот", a, 1) != pack_id("mine-пёс", a, 1)
    assert pack_id("mine-кот", a, 1).isascii()
    assert len(pack_id("x" * 500, a, 1)) < 128


def test_titles():
    assert pack_titles("  My\nCats ", [Group(True, [])]) == ["My Cats"]
    assert pack_titles("Cats", [Group(True, [])] * 2) == ["Cats (1/2)", "Cats (2/2)"]
    assert max(map(len, pack_titles("x" * 200, [Group(True, [])] * 12))) <= 128


def test_file_contents(tmp_path):
    webp = make_static(tmp_path / "s.webp", (512, 512)).read_bytes()
    made = build("Cats.s1", "Cats / Dogs", "Peel", False, [(webp, "😀"), (webp, ""), (webp, "🐱")])
    assert made.filename == "Cats - Dogs.wastickers"
    archive = zipfile.ZipFile(io.BytesIO(made.data))
    manifest = json.loads(archive.read("pack.json"))
    assert set(archive.namelist()) == {"pack.json", "title.txt", "author.txt", "tray.png",
                                       "01.webp", "02.webp", "03.webp"}
    assert [s["emojis"] for s in manifest["stickers"]] == [["😀"], ["🙂"], ["🐱"]]
    tray = archive.read("tray.png")
    assert Image.open(io.BytesIO(tray)).size == (96, 96) and len(tray) <= 50 * 1024
    again = build("Cats.s1", "Cats / Dogs", "Peel", False, [(webp, "😀"), (webp, ""), (webp, "🐶")])
    assert json.loads(zipfile.ZipFile(io.BytesIO(again.data)).read("pack.json"))["version"] != manifest["version"]
