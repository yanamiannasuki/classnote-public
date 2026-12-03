#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把豆包导出的 Markdown 文稿转成我们流水线可用的纯文本。

豆包格式（示例）：
    # 示例课程1

    录音时间：2026-09-21 18:02 - 2026-09-21 20:52
    某某大学(某某校区)

    @说话人 1  00:00
    正文段落...

    @说话人 2  02:20
    正文段落...

转换目标：
    1. 去掉标题、元信息、图片链接、转义符
    2. 去掉 @说话人 N 标记，但**保留时间戳**（可选）
    3. 输出纯文本，每段一行 —— 与 transcribe.py 的 .txt 一致
    4. 另存一份带时间戳的 txt（供章节导航用）

用法：
    python src/convert_doubao.py <输入.md> [--out-dir 目录] [--apply]
"""
import argparse
import io
import os
import re
import sys

# 图片（飞书内链）
IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
# @说话人 N  00:00  或  @说话人 N 00:00
SPEAKER_RE = re.compile(r"^@?说话人\s*(\d+)\s+(\d{1,2}:\d{2}(?::\d{2})?)\s*$")
# 元信息行
# 元信息行：录音时间/地点/学校，或形如「…校区」的独立行
META_RE = re.compile(r"^(录音时间|录像时间|地点|学校|校区|.{0,12}校区)\s*[:：]?")


def unescape_md(s):
    """去掉豆包导出的 Markdown 转义（\\- \\( \\) \\_ 等）。"""
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!~|>])", r"\1", s)


def parse_doubao(path):
    """返回 (segments, meta)。

    segments: [(时间戳字符串, 正文), ...]
    meta: dict（录音时间等）
    """
    raw = io.open(path, encoding="utf-8").read()
    lines = raw.splitlines()

    meta = {}
    segments = []
    cur_ts = None
    buf = []

    def flush():
        if buf:
            text = " ".join(x.strip() for x in buf if x.strip())
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                segments.append((cur_ts or "", text))
            buf.clear()

    for line in lines:
        s = line.rstrip()
        stripped = s.strip()

        # 图片行直接跳过
        if IMG_RE.search(stripped):
            stripped = IMG_RE.sub("", stripped).strip()
            if not stripped:
                continue

        # 说话人 + 时间戳行：新段开始
        m = SPEAKER_RE.match(stripped)
        if m:
            flush()
            cur_ts = m.group(2)
            continue

        # 一级标题 / 元信息
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            if title:
                meta.setdefault("title", title)
            flush()
            continue
        if stripped.startswith(">"):
            # 引用块（如有）当正文
            stripped = stripped.lstrip("> ").strip()
        if not stripped:
            # 空行：段落结束
            flush()
            continue
        if META_RE.match(stripped) and ("202" in stripped or "校区" in stripped
                                        or "点" in stripped[:8]):
            if "：" in stripped or ":" in stripped:
                k, v = re.split(r"[:：]", stripped, maxsplit=1)
                meta[k.strip()] = unescape_md(v.strip())
            else:
                meta.setdefault("place", unescape_md(stripped))
            continue

        buf.append(unescape_md(stripped))

    flush()
    return segments, meta


def to_plain_txt(segments):
    """纯文本（与 transcribe.py 的 .txt 同构）：每段一行。"""
    return "\n".join(t for _, t in segments) + "\n"


def to_ts_txt(segments):
    """带时间戳的文本：[MM:SS] 正文 —— 供第二环生成章节导航。"""
    out = []
    for ts, text in segments:
        out.append(f"[{ts}] {text}" if ts else text)
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser(description="豆包 Markdown 文稿 → 流水线纯文本")
    ap.add_argument("input", help="豆包导出的 .md 文件")
    ap.add_argument("--out-dir", default=None, help="输出目录（默认同目录）")
    ap.add_argument("--name", default=None, help="输出文件名（不含扩展名）")
    ap.add_argument("--apply", action="store_true", help="实际写文件（默认只预演）")
    args = ap.parse_args()

    if not os.path.isfile(args.input):
        print(f"文件不存在: {args.input}")
        return 1

    segments, meta = parse_doubao(args.input)
    if not segments:
        print("没有解析出任何正文段，格式可能不符")
        return 1

    total_chars = sum(len(t) for _, t in segments)
    print(f"输入      : {args.input}")
    print(f"标题      : {meta.get('title', '?')}")
    print(f"录音时间  : {meta.get('录音时间', '?')}")
    print(f"段落数    : {len(segments)}")
    print(f"总字数    : {total_chars:,}")
    print(f"末段      : {segments[-1][0] or '?'} —— {segments[-1][1][:40]}")

    out_dir = args.out_dir or os.path.dirname(os.path.abspath(args.input))
    stem = args.name or os.path.splitext(os.path.basename(args.input))[0]
    p_txt = os.path.join(out_dir, stem + ".txt")
    p_ts = os.path.join(out_dir, stem + "_带时间戳.txt")

    if not args.apply:
        print()
        print("--- 预演：纯文本前 6 行 ---")
        for l in to_plain_txt(segments).splitlines()[:6]:
            print(f"  {l[:90]}")
        print()
        print("--- 预演：带时间戳前 6 行 ---")
        for l in to_ts_txt(segments).splitlines()[:6]:
            print(f"  {l[:90]}")
        print()
        print("加 --apply 才实际写文件。")
        return 0

    with io.open(p_txt, "w", encoding="utf-8", newline="\n") as f:
        f.write(to_plain_txt(segments))
    with io.open(p_ts, "w", encoding="utf-8", newline="\n") as f:
        f.write(to_ts_txt(segments))
    print()
    print(f"已写入 {p_txt}  ({os.path.getsize(p_txt):,} 字节)")
    print(f"已写入 {p_ts}  ({os.path.getsize(p_ts):,} 字节)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
