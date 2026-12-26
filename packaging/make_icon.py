"""Generate multi-size native application icons."""

import struct
import subprocess
import sys
from pathlib import Path

from PyQt6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPen


def draw(size):
    im = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(Qt.GlobalColor.transparent)
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(size / 100, size / 100)
    p.setPen(Qt.PenStyle.NoPen)
    grad = QLinearGradient(10, 5, 85, 95)
    grad.setColorAt(0, QColor("#8bb5ff"))
    grad.setColorAt(1, QColor("#335ee8"))
    p.setBrush(grad)
    p.drawRoundedRect(QRectF(5, 5, 90, 90), 22, 22)
    pen = QPen(QColor("#0b183a"), 7)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    for x, y, u, v in [(50, 25, 50, 59), (34, 45, 50, 61), (50, 61, 66, 45), (30, 75, 70, 75)]:
        p.drawLine(QPointF(x, y), QPointF(u, v))
    p.end()
    return im


root = Path(sys.argv[1])
if sys.platform == "darwin":
    folder = root / "HyDownload.iconset"
    folder.mkdir(exist_ok=True)
    for n in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            suffix = "@2x" if scale == 2 else ""
            assert draw(n * scale).save(str(folder / f"icon_{n}x{n}{suffix}.png"))
    subprocess.run(["iconutil", "-c", "icns", str(folder)], check=True)
else:
    sizes = [16, 32, 48, 64, 128, 256]
    offset = 6 + 16 * len(sizes)
    data = bytearray()
    with (root / "HyDownload.ico").open("wb") as out:
        out.write(struct.pack("<HHH", 0, 1, len(sizes)))
        for size in sizes:
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            assert draw(size).save(buf, "PNG")
            raw = bytes(buf.data())
            out.write(
                struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(raw), offset + len(data))
            )
            data.extend(raw)
        out.write(data)
