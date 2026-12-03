#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""生成 classnote 的图标（多尺寸 .ico + favicon.png）。

设计意图
--------
沿用界面的三色：墨 #17181A / 纸 #FAFAF7 / 荧光笔 #F4DE6A。

* 外框：墨色圆角方块 —— 小尺寸下轮廓最清楚
* 内页：纸色圆角矩形，像一本翻开的笔记
* 三条墨色横线：正文
* 中间那条盖一道荧光笔：呼应界面里"当前读到哪一讲"的标记

为什么不用现成的开源图标（Lucide 等）：线性图标在 16px 任务栏里会糊成一片，
而且市面上的笔记图标长得都差不多。这个实心版在小尺寸下有明确剪影。

生成物：
  icon.ico        Windows 快捷方式用（含 16/24/32/48/64/128/256）
  favicon.png     浏览器标签页用（64px）
  icon-256.png    预览用
"""
import os
import struct
import sys

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))

INK = (23, 24, 26, 255)         # #17181A
PAPER = (250, 250, 247, 255)    # #FAFAF7
MARKER = (244, 222, 106, 255)   # #F4DE6A
CLEAR = (0, 0, 0, 0)

# 画布用大尺寸再缩，边缘才干净
S = 1024


def rr(draw, box, radius, fill):
    draw.rounded_rectangle(box, radius=radius, fill=fill)


def build():
    img = Image.new("RGBA", (S, S), CLEAR)
    d = ImageDraw.Draw(img)

    pad = int(S * 0.04)
    rr(d, (pad, pad, pad * 1, pad * 1), 0, CLEAR)  # 占位，无实义

    # ---- 外层：墨色圆角方块 ----
    outer = (pad, pad, S - pad, S - pad)
    rr(d, outer, radius=int(S * 0.22), fill=INK)

    # ---- 内页：纸色圆角矩形 ----
    m = int(S * 0.17)
    page = (outer[0] + m, outer[1] + m, outer[2] - m, outer[3] - m)
    rr(d, page, radius=int(S * 0.055), fill=PAPER)

    left, top, right, bottom = page
    pw = right - left
    ph = bottom - top

    # ---- 三条正文横线 ----
    line_h = max(2, int(ph * 0.075))
    xs0 = left + int(pw * 0.16)
    xs1 = right - int(pw * 0.16)
    ys = [top + int(ph * 0.28), top + int(ph * 0.50), top + int(ph * 0.72)]
    widths = [1.0, 0.92, 0.70]          # 第三行短一点，像段落结尾
    for y, wfrac in zip(ys, widths):
        d.rounded_rectangle(
            (xs0, y - line_h // 2, xs0 + int((xs1 - xs0) * wfrac), y + line_h // 2),
            radius=line_h // 2, fill=INK)

    # ---- 荧光笔：盖住中间那条 ----
    # 单独画在一层上、略微倾斜，再半透明叠回去 —— 像真的用笔划了一道，
    # 而不是一个规整的色块（规整色块看起来像"设计软件默认图形"）。
    my = ys[1]
    bar_h = int(ph * 0.21)
    bx0 = xs0 - int(pw * 0.06)
    bx1 = xs0 + int((xs1 - xs0) * 0.98)
    layer_w = bx1 - bx0 + int(pw * 0.10)
    layer_h = bar_h * 3
    layer = Image.new("RGBA", (layer_w, layer_h), CLEAR)
    ld = ImageDraw.Draw(layer)
    ld.rounded_rectangle(
        (int(pw * 0.05), layer_h // 2 - bar_h // 2,
         layer_w - int(pw * 0.05), layer_h // 2 + bar_h // 2),
        radius=bar_h // 3, fill=(244, 222, 106, 205))
    layer = layer.rotate(-3.2, resample=Image.BICUBIC, expand=False)
    img.alpha_composite(layer, (bx0, my - layer_h // 2))

    return img


def write_ico_bmp(img, path, sizes):
    """自己写 ICO 容器 —— 每个尺寸都用**32 位 BMP(DIB)**，不用 PNG。

    为什么不用 PIL 的 `save(format="ICO")`：这个 Pillow 版本会把各尺寸都写成
    PNG 压缩条目（整个文件才 11 KB，而 BMP 应该在 90 KB 以上）。
    部分 Windows Shell 版本不认 PNG-in-ICO，表现为快捷方式显示成空白页 ——
    实测就是这样：换成系统图标立刻正常，换回这个 .ico 又是空白。

    ICO 结构：
        ICONDIR (6 字节) + N × ICONDIRENTRY (16 字节) + N 段图像数据
    每段图像数据：
        BITMAPINFOHEADER(40) + XOR 位图（BGRA，自下而上）+ AND 掩码（1bpp，全 0）
    """
    n = len(sizes)
    images = []
    for s in sizes:
        im = img.resize((s, s), Image.LANCZOS)
        px = im.load()
        # XOR：BGRA，自下而上
        rows = []
        for y in range(s - 1, -1, -1):
            row = bytearray()
            for x in range(s, ):
                pass
            row = bytearray()
            for x in range(s):
                r, g, b, a = px[x, y]
                row += bytes((b, g, r, a))
            rows.append(bytes(row))
        xor = b"".join(rows)
        # AND 掩码：每行按 4 字节对齐，全 0（交给 alpha 通道）
        mask_row = ((s + 31) // 32) * 4
        and_mask = b"\x00" * (mask_row * s)
        header = struct.pack(
            "<IiiHHIIiiII",
            40,            # biSize
            s,             # biWidth
            s * 2,         # biHeight（XOR + AND 两半）
            1,             # biPlanes
            32,            # biBitCount
            0,             # biCompression = BI_RGB
            len(xor) + len(and_mask),
            0, 0, 0, 0,
        )
        images.append((s, header + xor + and_mask))

    out = bytearray()
    out += struct.pack("<HHH", 0, 1, n)          # reserved, type=1(icon), count

    offset = 6 + 16 * n
    entries = bytearray()
    for s, blob in images:
        w = 0 if s >= 256 else s
        h = 0 if s >= 256 else s
        entries += struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(blob), offset)
        offset += len(blob)
    out += entries
    for _s, blob in images:
        out += blob

    with open(path, "wb") as fh:
        fh.write(bytes(out))


def main():
    big = build()
    sizes = [16, 24, 32, 48, 64, 128]

    ico_path = os.path.join(HERE, "icon.ico")
    write_ico_bmp(big, ico_path, sizes)

    # 桌面快捷方式用的那一份要放在**短路径**下。
    # 实测：同一个 .ico 放在
    #   C:\some\deep\nested\folder\structure\project\assets\icons\classnote.ico（92 字符）
    # 快捷方式显示空白页；复制到
    #   C:\Users\<你的用户名>\AppData\Roaming\classnote\icon.ico（50 字符）
    # 就正常了。路径长度是这里的坑，不是文件格式（对照过 .NET 生成的 ico 也一样）。
    appdata_copy = None
    try:
        appdir = os.path.join(os.environ.get("APPDATA", ""), "classnote")
        if appdir and os.environ.get("APPDATA"):
            os.makedirs(appdir, exist_ok=True)
            appdata_copy = os.path.join(appdir, "icon.ico")
            with open(ico_path, "rb") as src, open(appdata_copy, "wb") as dst:
                dst.write(src.read())
    except OSError:
        appdata_copy = None

    fav = os.path.join(HERE, "favicon.png")
    big.resize((64, 64), Image.LANCZOS).save(fav, format="PNG")

    prev = os.path.join(HERE, "icon-256.png")
    big.resize((256, 256), Image.LANCZOS).save(prev, format="PNG")

    # 小尺寸预览拼图：一眼看出 16px 认不认得出
    sheet = Image.new("RGBA", (16 + 24 + 32 + 48 + 64 + 5 * 24, 96), (255, 255, 255, 255))
    x = 12
    for s in (16, 24, 32, 48, 64):
        im = big.resize((s, s), Image.LANCZOS)
        sheet.alpha_composite(im, (x, 48 - s // 2))
        x += s + 20
    sheet_path = os.path.join(HERE, "icon-preview.png")
    sheet.save(sheet_path, format="PNG")

    for p in (ico_path, fav, prev, sheet_path):
        print("  %-22s %6.1f KB" % (os.path.basename(p), os.path.getsize(p) / 1024))
    if appdata_copy:
        print("  %-22s %6.1f KB  ← 桌面快捷方式用这一份（短路径）"
              % (appdata_copy, os.path.getsize(appdata_copy) / 1024))
    return 0


if __name__ == "__main__":
    sys.exit(main())
