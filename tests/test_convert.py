import io
import re
import subprocess
import sys

import pytest
from PIL import Image

from fixtures import disc_frames, make_static, make_tgs, make_webm
from peel_bot.convert import MAX_ANIMATED_BYTES, MAX_STATIC_BYTES, convert


def webpmux_durations(data: bytes, tmp_path) -> list[int]:
    """Frame durations according to Google's own tool rather than Pillow."""
    path = tmp_path / "check.webp"
    path.write_bytes(data)
    info = subprocess.run(["webpmux", "-info", str(path)], capture_output=True, text=True, check=True).stdout
    assert "Canvas size: 512 x 512" in info, info
    rows = re.findall(r"^\s*\d+:\s+\d+\s+\d+\s+\S+\s+\d+\s+\d+\s+(\d+)", info, re.M)
    return [int(r) for r in rows]


def check_animated(data: bytes, tmp_path) -> list[int]:
    assert len(data) <= MAX_ANIMATED_BYTES
    durations = webpmux_durations(data, tmp_path)
    assert len(durations) >= 2
    assert min(durations) >= 8
    assert sum(durations) <= 10_000
    return durations


def first_frame(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data)).convert("RGBA")


def test_tgs(tmp_path):
    data = convert("tgs", make_tgs(tmp_path / "a.tgs"))
    assert sum(check_animated(data, tmp_path)) == 1000
    image = first_frame(data)
    assert image.getpixel((5, 5))[3] == 0
    r, g, b, a = image.getpixel((150, 256))
    assert r > 230 and g < 30 and b < 30 and a == 255


def test_tgs_translucent_colour_is_not_darkened(tmp_path):
    data = convert("tgs", make_tgs(tmp_path / "a.tgs", opacity=50))
    r, _, _, a = first_frame(data).getpixel((150, 256))
    assert 110 < a < 140
    assert r > 225


def test_tgs_has_no_blank_frame_at_the_end(tmp_path):
    data = convert("tgs", make_tgs(tmp_path / "a.tgs"))
    image = Image.open(io.BytesIO(data))
    for i in range(image.n_frames):
        image.seek(i)
        assert image.convert("RGBA").getchannel("A").getextrema()[1] == 255, f"frame {i} is blank"


def test_webm_keeps_transparency_and_is_padded(tmp_path):
    data = convert("webm", make_webm(tmp_path / "v.webm", disc_frames()))
    assert sum(check_animated(data, tmp_path)) == 1000
    image = first_frame(data)
    assert image.getpixel((5, 5))[3] == 0  # padding
    assert image.getpixel((500, 256))[3] < 10  # transparent part of the video
    r, _, b, a = image.getpixel((160, 64 + 180))
    assert b > 200 and r < 60 and a > 245


def test_loop_starts_on_a_full_frame(tmp_path):
    data = convert("webm", make_webm(tmp_path / "v.webm", disc_frames(empty_until=8)))
    check_animated(data, tmp_path)
    assert first_frame(data).getchannel("A").getextrema()[1] > 245


def test_motionless_animation_still_counts_as_animated(tmp_path):
    data = convert("tgs", make_tgs(tmp_path / "a.tgs", frames=20, moving=False))
    assert len(check_animated(data, tmp_path)) == 2


def test_long_video_is_trimmed(tmp_path):
    data = convert("webm", make_webm(tmp_path / "v.webm", disc_frames(110, (128, 128)), fps=10))
    assert 9_900 <= sum(check_animated(data, tmp_path)) <= 10_000


def test_noisy_video_is_squeezed_under_the_limit(tmp_path):
    noise = [Image.effect_noise((512, 512), 120).convert("RGBA") for _ in range(90)]
    data = convert("webm", make_webm(tmp_path / "v.webm", noise, bitrate="8M"))
    assert 2_900 <= sum(check_animated(data, tmp_path)) <= 3_100


@pytest.mark.parametrize("size", [(512, 300), (200, 512), (100, 100)])
def test_static(tmp_path, size):
    data = convert("static", make_static(tmp_path / "s.webp", size))
    image = Image.open(io.BytesIO(data))
    assert image.size == (512, 512) and image.n_frames == 1
    assert len(data) <= MAX_STATIC_BYTES
    assert image.convert("RGBA").getpixel((0, 0))[3] == 0


def test_noisy_static_is_squeezed_under_the_limit(tmp_path):
    path = tmp_path / "s.webp"
    Image.effect_noise((512, 512), 120).convert("RGBA").save(path, "WEBP", lossless=True)
    assert len(convert("static", path)) <= MAX_STATIC_BYTES


def test_static_can_join_an_animated_pack(tmp_path):
    data = convert("static", make_static(tmp_path / "s.webp", (512, 512)), animate=True)
    assert len(check_animated(data, tmp_path)) == 2


def test_broken_file_fails_with_a_reason(tmp_path):
    source, target = tmp_path / "bad.tgs", tmp_path / "out.webp"
    source.write_bytes(b"not a sticker")
    run = subprocess.run([sys.executable, "-m", "peel_bot.convert", "tgs", str(source), str(target)],
                         capture_output=True, text=True)
    assert run.returncode == 1 and "gzip" in run.stderr.lower()
    assert not target.exists()


def test_dropped_frames_keep_the_original_pace():
    """At 20fps from 30fps every third frame goes, so the gaps must alternate rather than be even."""
    frames = [Image.effect_noise((512, 512), 90).convert("RGBA").resize((40, 40)).resize((512, 512)) for _ in range(30)]
    import peel_bot.convert as module

    seen = []
    def record(picked, durations, lowest):
        seen.append(durations)
        return b"x" if len(picked) == 20 else None
    original, module.best_that_fits = module.best_that_fits, record
    try:
        module.encode_animated(frames, 30)
    finally:
        module.best_that_fits = original
    assert sum(seen[-1]) == 1000 and seen[-1][:4] == [33, 67, 33, 67]
