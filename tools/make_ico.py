# -*- coding: utf-8 -*-
"""由 theme._icon_pixmap 生成 build/app.ico，供 PyInstaller 设置 exe 图标。

不依赖 Pillow：ICO 允许直接内嵌 PNG（Vista 以后都支持），
自己拼 6 字节头 + 每张 16 字节目录项即可。
运行：.venv\\Scripts\\python.exe tools\\make_ico.py
"""
import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

SIZES = (16, 24, 32, 48, 64, 128, 256)
OUT = os.path.join(ROOT, "build", "app.ico")


def main() -> int:
    from PySide6.QtCore import QBuffer, QByteArray
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])  # noqa: F841

    from app.ui import theme

    blobs = []
    for s in SIZES:
        pm = theme._icon_pixmap(s)
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QBuffer.WriteOnly)
        pm.save(buf, "PNG")
        buf.close()
        blobs.append((s, bytes(ba.data())))

    # ICONDIR
    out = bytearray(struct.pack("<HHH", 0, 1, len(blobs)))
    offset = 6 + 16 * len(blobs)
    entries = bytearray()
    for s, data in blobs:
        dim = 0 if s >= 256 else s          # 256 用 0 表示
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    out += entries
    for _, data in blobs:
        out += data

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "wb") as f:
        f.write(out)
    print("写出 %s，%d 个尺寸，共 %d 字节" % (OUT, len(blobs), len(out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
