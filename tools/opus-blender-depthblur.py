"""Derive the out-of-focus overview plate used by the stage's focus pull.

Runs outside Blender (Pillow + NumPy) on the shipped path-traced plate:
    python -I tools/opus-blender-depthblur.py
Reads  app/assets/evapo-rate-runtime/chamber/base.webp (2880 x 1440, RGBA)
Writes app/assets/evapo-rate-runtime/chamber/base_blur.webp (1440 x 720)

The blur is done on premultiplied colour so transparent surroundings never
darken the edges, and the result is stored with straight alpha like every
other plate. Being soft by construction, half resolution loses nothing.
"""
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "app" / "assets" / "evapo-rate-runtime" / "chamber"
RADIUS = 7.0          # Gaussian radius at 1440 px width (= 14 px on the full plate)


def main():
    src = Image.open(FOLDER / "base.webp").convert("RGBA")
    half = src.resize((src.width // 2, src.height // 2), Image.Resampling.LANCZOS)
    a = np.asarray(half).astype(np.float32) / 255.0
    pre = a.copy()
    pre[:, :, :3] *= pre[:, :, 3:4]
    channels = []
    for i in range(4):
        band = Image.fromarray(np.clip(pre[:, :, i] * 255.0, 0, 255).astype(np.uint8))
        channels.append(np.asarray(band.filter(ImageFilter.GaussianBlur(RADIUS))).astype(np.float32) / 255.0)
    blurred = np.stack(channels, axis=2)
    alpha = blurred[:, :, 3:4]
    rgb = np.where(alpha > 1e-4, blurred[:, :, :3] / np.maximum(alpha, 1e-4), 0.0)
    out = np.concatenate([np.clip(rgb, 0, 1), alpha], axis=2)
    image = Image.fromarray((out * 255.0 + 0.5).astype(np.uint8), "RGBA")
    path = FOLDER / "base_blur.webp"
    image.save(path, "WEBP", quality=82, method=6)
    edge = max(int(out[0, :, 3].max() * 255), int(out[-1, :, 3].max() * 255),
               int(out[:, 0, 3].max() * 255), int(out[:, -1, 3].max() * 255))
    print(path, image.size, path.stat().st_size, "bytes", "edge alpha", edge)


if __name__ == "__main__":
    main()
