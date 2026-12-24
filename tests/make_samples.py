"""Write sample .wastickers files with the real converter: python tests/make_samples.py FOLDER"""

import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).parent))
from fixtures import disc_frames, make_static, make_tgs, make_webm  # noqa: E402

from peel_bot.convert import convert  # noqa: E402
from peel_bot.pack import build  # noqa: E402

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory() as folder:
    tmp = Path(folder)
    moving = [convert("tgs", make_tgs(tmp / "a.tgs")),
              convert("webm", make_webm(tmp / "b.webm", disc_frames())),
              convert("static", make_static(tmp / "c.webp"), animate=True),
              convert("tgs", make_tgs(tmp / "d.tgs", opacity=60))]
    still = []
    for i, colour in enumerate(["#f97316", "#8b5cf6", "#10b981"]):
        image = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        ImageDraw.Draw(image).rounded_rectangle((60, 60, 452, 452), 40 + i * 70, fill=colour)
        image.save(tmp / "s.webp", "WEBP", lossless=True)
        still.append(convert("static", tmp / "s.webp"))
for name, title, animated, webps in [("animated", "Moving discs", True, moving), ("static", "Shapes", False, still)]:
    pack = build(f"Sample.{name}", title, "Peel", animated, [(w, e) for w, e in zip(webps, "😀🚀🐱🎉")])
    (out / f"{name}.wastickers").write_bytes(pack.data)
    print(name, len(pack.data) // 1024, "KB")
