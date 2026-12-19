"""Render app/assets/kcm.svg into a multi-size Windows ICO (PNG entries).

Small sizes get optical adjustments instead of plain downscaling:
- the tile is pixel-snapped so its edge is crisp at every size;
- 16-24 px: heavier line, larger vapour points, finest details dropped;
- 32-48 px: slightly heavier line, surface hairline dropped.
"""
from pathlib import Path
import struct
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "qt_vendor"))
from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

SVG = ROOT / "app" / "assets" / "kcm.svg"
SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
NS = "http://www.w3.org/2000/svg"
TILE = (16.0, 224.0)          # tile origin and size in the 256 design grid
ET.register_namespace("", NS)


def variant(size):
    """The source SVG with optical adjustments for one target size."""
    tree = ET.parse(SVG)
    root = tree.getroot()
    by_id = {el.get("id"): el for el in root.iter() if el.get("id")}

    def drop(*ids):
        for parent in root.iter():
            for child in list(parent):
                if child.get("id") in ids:
                    parent.remove(child)

    if size <= 24:
        by_id["line"].set("stroke-width", "24")
        by_id["vapour1"].set("r", "11")
        by_id["vapour2"].set("r", "8.5")
        drop("vapour3", "surface", "edge")
    elif size <= 48:
        by_id["line"].set("stroke-width", "17")
        by_id["vapour1"].set("r", "8")
        by_id["vapour2"].set("r", "6.5")
        by_id["vapour3"].set("r", "5")
        drop("surface")
    return ET.tostring(root, encoding="utf-8")


def render(size):
    renderer = QSvgRenderer(QByteArray(variant(size)))
    assert renderer.isValid(), size
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    # Snap the tile to whole pixels: margin m, tile spans [m, size - m].
    margin = max(1, round(size * TILE[0] / 256))
    scale = (size - 2 * margin) / TILE[1]
    origin = margin - TILE[0] * scale
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    renderer.render(painter, QRectF(origin, origin, 256 * scale, 256 * scale))
    painter.end()
    return image


def main():
    images = []
    for size in SIZES:
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        assert render(size).save(buffer, "PNG")
        images.append((size, bytes(data)))
    offset = 6 + 16 * len(images)
    directory = bytearray(struct.pack("<HHH", 0, 1, len(images)))
    payload = bytearray()
    for size, png in images:
        directory.extend(struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(png), offset))
        payload.extend(png)
        offset += len(png)
    destination = ROOT / "app" / "assets" / "kcm.ico"
    destination.write_bytes(directory + payload)
    print(destination)


if __name__ == "__main__":
    main()
