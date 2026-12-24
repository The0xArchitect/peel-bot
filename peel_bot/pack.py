"""Group converted stickers into packs WhatsApp accepts, and write them as files."""

import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass

from PIL import Image

# Bump when finished files change, so saved packs are made again.
VERSION = 1

MIN_STICKERS = 3
MAX_STICKERS = 30
MAX_NAME = 128
MAX_TRAY_BYTES = 50 * 1024
DEFAULT_EMOJI = "🙂"


class TooFewStickers(Exception):
    pass


@dataclass(frozen=True)
class Group:
    animated: bool
    members: list[int]  # positions in the list given to plan()


@dataclass(frozen=True)
class PackFile:
    filename: str
    title: str
    count: int
    animated: bool
    data: bytes


def plan(moving: list[bool]) -> list[Group]:
    """Split stickers into packs of 3 to 30 that are all animated or all static.

    Static stickers placed in an animated group must be converted with `animate`.
    """
    if len(moving) < MIN_STICKERS:
        raise TooFewStickers
    animated = [i for i, m in enumerate(moving) if m]
    static = [i for i, m in enumerate(moving) if not m]
    if animated and static:
        short = max(0, MIN_STICKERS - len(animated))
        if len(static) - short < MIN_STICKERS:
            short = len(static)
        animated = sorted(animated + static[:short])
        static = static[short:]
    return [
        Group(kind, chunk)
        for kind, members in ((True, animated), (False, static))
        for chunk in split(members)
    ]


def split(members: list[int]) -> list[list[int]]:
    chunks = [members[i : i + MAX_STICKERS] for i in range(0, len(members), MAX_STICKERS)]
    if len(chunks) > 1 and len(chunks[-1]) < MIN_STICKERS:
        needed = MIN_STICKERS - len(chunks[-1])
        chunks[-1] = chunks[-2][-needed:] + chunks[-1]
        chunks[-2] = chunks[-2][:-needed]
    return chunks


def pack_id(source: str, group: Group, number: int) -> str:
    """The same source always gives the same id, so converting again updates the pack."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "", source)
    if safe != source or not safe or len(safe) > 90:
        safe = f"{safe[:70]}-{hashlib.sha256(source.encode()).hexdigest()[:10]}"
    return f"{safe}.{'a' if group.animated else 's'}{number}"


def pack_titles(title: str, groups: list[Group]) -> list[str]:
    title = " ".join(title.split()) or "Stickers"
    if len(groups) == 1:
        return [title[:MAX_NAME]]
    return [f"{title[: MAX_NAME - 12]} ({i}/{len(groups)})" for i in range(1, len(groups) + 1)]


def build(identifier: str, title: str, publisher: str, animated: bool, stickers: list[tuple[bytes, str]]) -> PackFile:
    """`stickers` holds (webp, emoji) pairs in display order."""
    if not MIN_STICKERS <= len(stickers) <= MAX_STICKERS:
        raise ValueError(f"a pack needs {MIN_STICKERS} to {MAX_STICKERS} stickers, got {len(stickers)}")
    tray = tray_icon(stickers[0][0])
    digest = hashlib.sha256(title.encode() + tray)
    files, entries = [], []
    for number, (webp, emoji) in enumerate(stickers, 1):
        name = f"{number:02}.webp"
        files.append((name, webp))
        entries.append({"file": name, "emojis": [emoji or DEFAULT_EMOJI]})
        digest.update(webp)
        digest.update(entries[-1]["emojis"][0].encode())
    manifest = {
        "format": 1,
        "id": identifier,
        "name": title,
        "publisher": publisher,
        "animated": animated,
        "version": digest.hexdigest()[:16],
        "tray": "tray.png",
        "stickers": entries,
    }
    out = io.BytesIO()
    # Stored, not deflated: WebP and PNG are compressed already.
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("pack.json", json.dumps(manifest, ensure_ascii=False, indent=1))
        # These two make the file readable by other .wastickers apps.
        archive.writestr("title.txt", title)
        archive.writestr("author.txt", publisher)
        archive.writestr("tray.png", tray)
        for name, webp in files:
            archive.writestr(name, webp)
    stem = re.sub(r"[^\w() -]", "", title.replace("/", "-")).strip()[:60] or "stickers"
    return PackFile(f"{stem}.wastickers", title, len(stickers), animated, out.getvalue())


def tray_icon(webp: bytes) -> bytes:
    with Image.open(io.BytesIO(webp)) as image:
        icon = image.convert("RGBA").convert("RGBa").resize((96, 96), Image.Resampling.LANCZOS).convert("RGBA")
    out = io.BytesIO()
    icon.save(out, "PNG", optimize=True)
    if out.tell() > MAX_TRAY_BYTES:
        raise ValueError("tray icon is too large")  # 96x96 RGBA is at most 36KB raw
    return out.getvalue()
