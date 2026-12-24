"""Convert one Telegram sticker into a WebP that WhatsApp accepts.

Run as a program, one process per sticker, so a file that crashes or hangs a
native decoder costs that sticker and nothing else:

    python -m peel_bot.convert {static|tgs|webm} INPUT OUTPUT [--animate]
"""

import argparse
import gzip
import io
import json
import subprocess
import sys
from pathlib import Path

from PIL import Image

SIZE = 512
MAX_STATIC_BYTES = 100 * 1024
MAX_ANIMATED_BYTES = 500 * 1024
MAX_DURATION_MS = 10_000
MAX_FPS = 30

# Bump when output changes, so cached conversions are redone.
VERSION = 2

# Tried in order. Quality drops before smoothness, and detail goes last.
# (frames per second, lowest quality allowed, detail as a fraction of full size)
STEPS = [(30, 25, 1.0), (20, 25, 1.0), (15, 20, 1.0), (10, 5, 1.0), (10, 5, 0.5), (8, 0, 0.25)]

# Transparency can cost more bytes than the picture. At 50 edges still look clean,
# so anything that doesn't fit at BEST uses that.
BEST = (85, 85)  # quality of colours, of transparency
GOOD = (75, 50)


class ConversionError(Exception):
    pass


def convert(kind: str, source: Path, animate: bool = False) -> bytes:
    """`animate` turns a static sticker into a (motionless) animated one."""
    if kind == "static":
        with Image.open(source) as im:
            image = fit(im.convert("RGBA"))
        return encode_animated([image], 1) if animate else encode_static(image)
    if kind == "tgs":
        frames, fps = decode_tgs(source)
    elif kind == "webm":
        frames, fps = decode_webm(source)
    else:
        raise ConversionError(f"unknown sticker type {kind!r}")
    if not frames:
        raise ConversionError("the sticker has no frames")
    frames = frames[: int(MAX_DURATION_MS / 1000 * fps)]
    return encode_animated(start_on_full_frame(frames), fps)


# Decoding


def decode_tgs(source: Path) -> tuple[list[Image.Image], float]:
    from rlottie_python import LottieAnimation

    data = gzip.decompress(source.read_bytes()).decode()
    lottie = json.loads(data)
    # rlottie counts one frame past the end, which can render blank.
    total = max(1, round(lottie["op"] - lottie["ip"]))
    fps = float(lottie["fr"])
    if fps <= 0:
        raise ConversionError("the animation has no frame rate")
    out_fps = min(fps, MAX_FPS)
    count = max(1, round(min(total / fps, MAX_DURATION_MS / 1000) * out_fps))
    with LottieAnimation.from_data(data) as animation:
        frames = []
        for i in range(count):
            number = min(total - 1, int(i * fps / out_fps))
            pixels = animation.lottie_animation_render(number, width=SIZE, height=SIZE)
            # rlottie's colours are premultiplied by alpha ("RGBa").
            image = Image.frombuffer("RGBa", (SIZE, SIZE), pixels, "raw", "BGRa", 0, 1)
            frames.append(image.convert("RGBA"))
    return frames, out_fps


def decode_webm(source: Path) -> tuple[list[Image.Image], float]:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-of", "json",
         "-show_entries", "stream=width,height,avg_frame_rate", str(source)],
        capture_output=True, check=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    width, height = stream["width"], stream["height"]
    top, bottom = map(int, stream["avg_frame_rate"].split("/"))
    fps = min(top / bottom, MAX_FPS) if top and bottom else MAX_FPS
    # ffmpeg's own VP9 decoder ignores the alpha plane; libvpx keeps it.
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(source), "-t", str(MAX_DURATION_MS / 1000),
         "-vf", f"fps={fps}", "-f", "rawvideo", "-pix_fmt", "rgba", "-"],
        capture_output=True, check=True,
    ).stdout
    step = width * height * 4
    frames = [
        fit(Image.frombytes("RGBA", (width, height), raw[at : at + step]))
        for at in range(0, len(raw) - step + 1, step)
    ]
    return frames, fps


# Shaping


def fit(image: Image.Image) -> Image.Image:
    """Scale to fit 512x512 and centre on transparency."""
    scale = SIZE / max(image.size)
    size = tuple(max(1, round(side * scale)) for side in image.size)
    if size != image.size:
        image = resize(image, size)
    if size == (SIZE, SIZE):
        return image
    canvas = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    canvas.paste(image, ((SIZE - size[0]) // 2, (SIZE - size[1]) // 2))
    return canvas


def resize(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    # Premultiplied, so hidden colours in transparent pixels don't bleed into edges.
    return image.convert("RGBa").resize(size, Image.Resampling.LANCZOS).convert("RGBA")


def start_on_full_frame(frames: list[Image.Image]) -> list[Image.Image]:
    """WhatsApp rests on the first frame, so rotate the loop if that one is mostly empty."""
    coverage = [sum(f.getchannel("A").resize((32, 32)).tobytes()) for f in frames]
    fullest = max(coverage)
    if coverage[0] >= fullest * 0.5:
        return frames
    start = next(i for i, c in enumerate(coverage) if c >= fullest * 0.9)
    return frames[start:] + frames[:start]


# Encoding


def encode_static(image: Image.Image) -> bytes:
    for quality in (95, 90, 80, 65, 50, 30, 10, 0):
        out = io.BytesIO()
        image.save(out, "WEBP", quality=quality, method=6)
        if out.tell() <= MAX_STATIC_BYTES:
            return out.getvalue()
    raise ConversionError("could not get the sticker under 100KB")


def encode_animated(frames: list[Image.Image], fps: float) -> bytes:
    if all(f.tobytes() == frames[0].tobytes() for f in frames[1:]):
        # The encoder merges identical frames, and WhatsApp rejects a one-frame
        # "animation". Change one corner pixel's alpha so that two survive.
        nudged = frames[0].copy()
        r, g, b, a = nudged.getpixel((0, 0))
        nudged.putpixel((0, 0), (r, g, b, a + 1 if a < 128 else a - 1))
        frames, fps = [frames[0], nudged], 2
    length_ms = min(MAX_DURATION_MS, round(len(frames) * 1000 / fps))
    for step_fps, lowest, detail in STEPS:
        if step_fps > fps and step_fps != STEPS[0][0]:
            continue
        count = min(len(frames), max(2, round(length_ms / 1000 * step_fps)))
        kept = [i * len(frames) // count for i in range(count)]
        # Each frame stays until the next kept one was due, so motion keeps its pace.
        starts = [i * length_ms // len(frames) for i in [*kept, len(frames)]]
        durations = [b - a for a, b in zip(starts, starts[1:])]
        picked = [frames[i] for i in kept]
        if detail < 1:
            small = (round(SIZE * detail),) * 2
            picked = [resize(resize(f, small), (SIZE, SIZE)) for f in picked]
        data = best_that_fits(picked, durations, lowest)
        if data:
            return data
    raise ConversionError("could not get the animation under 500KB")


def best_that_fits(frames: list[Image.Image], durations: list[int], lowest: int) -> bytes | None:
    if hopeless(frames, lowest):
        return None
    for quality, alpha in (BEST, GOOD):
        data = encode_frames(frames, durations, quality, alpha)
        if len(data) <= MAX_ANIMATED_BYTES:
            return data
    good_size = len(data)
    low = encode_frames(frames, durations, lowest, GOOD[1])
    if len(low) > MAX_ANIMATED_BYTES:
        return None
    # Size grows steadily with quality, so aim just under the limit instead of searching.
    share = (MAX_ANIMATED_BYTES * 0.96 - len(low)) / (good_size - len(low))
    quality = int(lowest + share * (GOOD[0] - lowest))
    if quality > lowest:
        data = encode_frames(frames, durations, quality, GOOD[1])
        if len(data) <= MAX_ANIMATED_BYTES:
            return data
    return low


def hopeless(frames: list[Image.Image], lowest: int) -> bool:
    """Whether a short run of frames shows that even `lowest` is far too big.

    Encoding everything takes seconds, so this is worth knowing first. Half as
    much again leaves room for a run that is busier than the rest.
    """
    run = 6
    if len(frames) <= run * 2:
        return False
    middle = len(frames) // 2
    sample = encode_frames(frames[middle : middle + run], [50] * run, lowest, GOOD[1])
    return len(sample) / run * len(frames) > MAX_ANIMATED_BYTES * 1.5


def encode_frames(frames: list[Image.Image], durations: list[int], quality: int, alpha: int) -> bytes:
    out = io.BytesIO()
    frames[0].save(
        out, "WEBP", save_all=True, append_images=frames[1:], loop=0, duration=durations,
        quality=quality, alpha_quality=alpha, method=2,
    )
    return out.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(prog="peel_bot.convert")
    parser.add_argument("kind", choices=["static", "tgs", "webm"])
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--animate", action="store_true")
    args = parser.parse_args()
    try:
        data = convert(args.kind, args.source, args.animate)
    except subprocess.CalledProcessError as error:
        print((error.stderr or b"").decode(errors="replace").strip()[-300:] or "ffmpeg failed", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1
    partial = args.target.with_suffix(".part")
    partial.write_bytes(data)
    partial.replace(args.target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
