#!/usr/bin/env python3
"""生成 AI 会议助手图标（纯标准库，无 PIL）。产出 RGBA PNG + 超采样抗锯齿。"""
import os
import struct
import zlib

BG = (26, 115, 232)
WHITE = (255, 255, 255)


def png_chunk(typ: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + typ + data
            + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))


def write_png(path, size, rows):
    raw = b"".join(b"\x00" + bytes(v for px in row for v in px) for row in rows)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8bit RGBA
    data = (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr)
            + png_chunk(b"IDAT", zlib.compress(raw, 9))
            + png_chunk(b"IEND", b""))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def rrect(x, y, x0, y0, x1, y1, r):
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def color_at(x, y, S):
    """返回 (r,g,b,a)，坐标为 0..S 的浮点。"""
    # 圆角底
    m = 0.0
    rad = 0.22 * S
    if not rrect(x, y, m, m, S - m, S - m, rad):
        return (0, 0, 0, 0)

    # 麦克风胶囊
    cw = 0.21 * S
    cap_x0, cap_x1 = 0.5 * S - cw / 2, 0.5 * S + cw / 2
    if rrect(x, y, cap_x0, 0.195 * S, cap_x1, 0.565 * S, cw / 2):
        return WHITE + (255,)

    # 下方半圆环（拾音弧）
    cx, cy = 0.5 * S, 0.525 * S
    rr = (x - cx) ** 2 + (y - cy) ** 2
    r_out, r_in = (0.235 * S) ** 2, (0.175 * S) ** 2
    if y >= cy - 0.01 * S and r_in <= rr <= r_out:
        return WHITE + (255,)

    # 支架
    if rrect(x, y, 0.472 * S, 0.695 * S, 0.528 * S, 0.795 * S, 0.028 * S):
        return WHITE + (255,)

    # 底座
    if rrect(x, y, 0.345 * S, 0.795 * S, 0.655 * S, 0.855 * S, 0.030 * S):
        return WHITE + (255,)

    return BG + (255,)


def render(size, ss=4):
    S = size
    rows = []
    for py in range(S):
        row = []
        for px in range(S):
            acc = [0, 0, 0, 0]
            for sy in range(ss):
                for sx in range(ss):
                    x = px + (sx + 0.5) / ss
                    y = py + (sy + 0.5) / ss
                    r, g, b, a = color_at(x, y, S)
                    acc[0] += r * a
                    acc[1] += g * a
                    acc[2] += b * a
                    acc[3] += a
            n = ss * ss
            a = acc[3] / n
            if a <= 0:
                row.append((0, 0, 0, 0))
            else:
                row.append((round(acc[0] / acc[3]), round(acc[1] / acc[3]),
                            round(acc[2] / acc[3]), round(a)))
        rows.append(row)
    return rows


if __name__ == "__main__":
    base = os.path.dirname(os.path.abspath(__file__))
    for size, paths in [
        (64, ["ICON.PNG", "app/ui/images/icon_64.png"]),
        (256, ["ICON_256.PNG", "app/ui/images/icon_256.png"]),
    ]:
        rows = render(size)
        for rel in paths:
            out = os.path.join(base, rel)
            write_png(out, size, rows)
            print("wrote", out)
