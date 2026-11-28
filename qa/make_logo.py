"""One-off: derive logo.png, logo-white.png, favicons from logo.jpeg (white backdrop -> alpha)."""
from pathlib import Path
import numpy as np
from PIL import Image

img = Path(__file__).resolve().parent.parent / "app/static/img"
a = np.asarray(Image.open(img / "logo.jpeg").convert("RGB")).astype(float)
alpha = 255 - a.min(axis=2)
alpha = np.where(alpha < 6, 0, alpha)  # kill jpeg noise on the backdrop
rgb = np.zeros_like(a)
m = alpha > 0
k = (alpha[m] / 255.0)[:, None]
rgb[m] = np.clip((a[m] - 255 * (1 - k)) / k, 0, 255)
rgba = np.dstack([rgb, alpha]).astype("uint8")
ys, xs = np.where(alpha > 0)
box = (xs.min(), ys.min(), xs.max() + 1, ys.max() + 1)
logo = Image.fromarray(rgba, "RGBA").crop(box)
side = max(logo.size)
sq = Image.new("RGBA", (side, side), (0, 0, 0, 0))
sq.paste(logo, ((side - logo.width) // 2, (side - logo.height) // 2))
sq = sq.resize((512, 512), Image.LANCZOS)
sq.save(img / "logo.png", optimize=True)
w = np.asarray(sq).copy(); w[..., :3] = 255
Image.fromarray(w, "RGBA").save(img / "logo-white.png", optimize=True)
# favicon: logo on white square so it reads on dark tabs
bg = Image.new("RGBA", (512, 512), (255, 255, 255, 255)); bg.alpha_composite(sq)
for s in (32, 180):
    bg.resize((s, s), Image.LANCZOS).save(img / ("favicon-32.png" if s == 32 else "apple-touch-icon.png"))
bg.save(img / "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)])
print("ok", box)
