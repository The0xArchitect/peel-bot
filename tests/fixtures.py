"""Small generated stickers in Telegram's three formats, so tests need no network."""

import gzip
import json
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw


def make_tgs(path: Path, frames: int = 60, fps: int = 60, opacity: int = 100, moving: bool = True) -> Path:
    """A red disc sliding across a transparent canvas."""
    if moving:
        position = {
            "a": 1,
            "k": [
                {"t": 0, "s": [150, 256, 0], "e": [360, 256, 0], "i": {"x": 1, "y": 1}, "o": {"x": 0, "y": 0}},
                {"t": frames},
            ],
        }
    else:
        position = {"a": 0, "k": [256, 256, 0]}
    lottie = {
        "tgs": 1, "v": "5.5.2", "fr": fps, "ip": 0, "op": frames, "w": 512, "h": 512, "nm": "t", "ddd": 0,
        "assets": [],
        "layers": [{
            "ddd": 0, "ind": 1, "ty": 4, "nm": "disc", "sr": 1, "ip": 0, "op": frames, "st": 0, "bm": 0, "ao": 0,
            "ks": {
                "o": {"a": 0, "k": opacity}, "r": {"a": 0, "k": 0}, "p": position,
                "a": {"a": 0, "k": [0, 0, 0]}, "s": {"a": 0, "k": [100, 100, 100]},
            },
            "shapes": [{"ty": "gr", "it": [
                {"ty": "el", "p": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [240, 240]}},
                {"ty": "fl", "c": {"a": 0, "k": [1, 0, 0, 1]}, "o": {"a": 0, "k": 100}},
                {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]},
                 "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}},
            ]}],
        }],
    }
    path.write_bytes(gzip.compress(json.dumps(lottie).encode()))
    return path


def make_webm(path: Path, images: list[Image.Image], fps: int = 30, bitrate: str = "400k") -> Path:
    """VP9 with an alpha plane, as Telegram stores video stickers."""
    width, height = images[0].size
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{width}x{height}",
         "-r", str(fps), "-i", "-", "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", bitrate,
         "-deadline", "realtime", "-cpu-used", "8", "-an", "-f", "webm", str(path)],
        input=b"".join(i.convert("RGBA").tobytes() for i in images), check=True,
    )
    return path


def disc_frames(count: int = 30, size: tuple[int, int] = (512, 384), empty_until: int = 0) -> list[Image.Image]:
    """A blue disc moving on transparency; the first `empty_until` frames are blank."""
    out = []
    for i in range(count):
        im = Image.new("RGBA", size, (0, 0, 0, 0))
        if i >= empty_until:
            x = 60 + i * 5
            ImageDraw.Draw(im).ellipse((x, 80, x + 200, 280), fill=(20, 60, 240, 255))
        out.append(im)
    return out


def make_static(path: Path, size: tuple[int, int] = (512, 300)) -> Path:
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(im).ellipse((40, 40, size[0] - 40, size[1] - 40), fill=(20, 180, 60, 255))
    im.save(path, "WEBP", lossless=True)
    return path
