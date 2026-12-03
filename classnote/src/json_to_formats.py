#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""从 transcribe.py 输出的 .json 重新生成 .txt 与 .srt。

为什么需要这个工具
------------------
转写时若只指定了部分 --formats，之后再想补其它格式，
不必重新跑一遍 GPU 转写 —— .json 里已含全部段落与时间戳。

也用于：转写完成后又对 JSON 做了后处理（如修正错字）时，
同步更新 txt / srt 两种格式。

用法
----
    python src/json_to_formats.py <输入.json> [--formats txt,srt] [--out-dir 目录]

例：
    python src/json_to_formats.py data/english/transcript/unit1.json
"""
import argparse
import io
import json
import os
import sys


def fmt_srt_time(seconds):
    """秒 → SRT 时间格式 00:00:00,000"""
    if seconds < 0:
        seconds = 0
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int(round((seconds - int(seconds)) * 1000))
    if ms == 1000:            # 四舍五入进位
        ms = 0
        s += 1
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def segments_to_txt(segments):
    return "\n".join(s["text"].strip() for s in segments) + "\n"


def char_len(text):
    """按"信息量"估长度：中日韩字符算 1，其它（含英文单词）按 0.5 计。

    用于把一段时间按文本长短比例分配给它覆盖的多个段落。
    """
    n = 0.0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff":
            n += 1.0
        elif ch.isalnum():
            n += 0.5
    return max(n, 0.5)


def fix_timestamp_overlaps(segments, verbose=False):
    """修正时间戳重叠 / 时间倒流。

    ★ 为什么需要（实测）
    ------------------------------------------------------------------
    某份长录音（用了 clip_timestamps 的）出现：

        段401: [2210.82 → 2240.80]  "谢谢大家"    ← 30 秒，实际仅约 2 秒
        段402: [2214.64 → 2217.72]  下 一句内容

    两句文本前后承接，但时间戳重叠 26 秒。根因是 Whisper 的**段级时间戳
    估计偶尔不准**（不是 clip 边界效应 —— 已实测排除）。

    影响：截图按时间对位会错乱；SRT 播放时字幕会闪跳。

    ★ 修正策略
    ------------------------------------------------------------------
    重叠区间 [前段.start, 后段.end] 内的所有段落，
    **按文本长度比例**重新分配时间（语速不变的假设）。

    这样：
      - 保证时间戳单调递增、不重叠
      - 总覆盖时长不变（只是重新分配）
      - 段落顺序与文本内容完全不动

    只做重新分配，**不改动任何文本**，因此对笔记质量零影响。
    """
    if not segments:
        return [], 0

    fixed_groups = 0
    # 深拷贝：不修改调用方传进来的对象
    out = [dict(s) for s in segments]

    i = 1
    while i < len(out):
        prev, cur = out[i - 1], out[i]
        if cur["start"] >= prev["end"] - 0.001:
            i += 1
            continue

        # 找到**真正重叠**的段落组。
        # 关键：判据是"下一段的 start 是否早于当前组的最大 end"，
        # 而不是简单地把后面所有段都拉进来 ——
        # 后者会把紧跟其后的**正常段落**无辜改动（实测踩过）。
        group = [i - 1, i]
        cur_end = max(out[i - 1]["end"], out[i]["end"])
        k = i + 1
        while k < len(out) and out[k]["start"] < cur_end - 0.001:
            group.append(k)
            cur_end = max(cur_end, out[k]["end"])
            k += 1

        members = [out[idx] for idx in group]
        start = members[0]["start"]
        end = max(m["end"] for m in members)
        span = end - start

        if span <= 0:
            # 退化情形：让后段依次接上前段
            t = start
            for m in members:
                dur = max(0.4, m["end"] - m["start"])
                m["start"] = round(t, 3)
                t += dur
                m["end"] = round(t, 3)
        else:
            # 按文本长度比例重新分配时间（假设语速不变）
            weights = [char_len(m["text"]) for m in members]
            total_w = sum(weights) or 1.0
            t = start
            for m, w in zip(members, weights):
                dur = span * (w / total_w)
                m["start"] = round(t, 3)
                t += dur
                m["end"] = round(t, 3)
            members[-1]["end"] = round(end, 3)

        fixed_groups += 1
        if verbose:
            print(f"  [修正] 段{group[0]}~{group[-1]} 时间戳重叠，"
                  f"按文本长度重新分配（{span:.1f}s / {len(members)} 段）")

        i = k

    return out, fixed_groups


def segments_to_srt(segments):
    blocks = []
    for i, s in enumerate(segments, 1):
        blocks.append(
            f"{i}\n"
            f"{fmt_srt_time(s['start'])} --> {fmt_srt_time(s['end'])}\n"
            f"{s['text'].strip()}\n"
        )
    return "\n".join(blocks)


def main():
    ap = argparse.ArgumentParser(
        description="从 transcribe.py 的 .json 重新生成 txt / srt")
    ap.add_argument("json_path", help="输入 .json 路径")
    ap.add_argument("--formats", default="txt,srt",
                    help="要生成哪些格式，默认 txt,srt")
    ap.add_argument("--out-dir", default=None,
                    help="输出目录，默认与输入同目录")
    ap.add_argument("--fix-overlaps", action="store_true",
                    help="修正时间戳重叠/时间倒流（按文本长度重新分配时间）")
    ap.add_argument("--write-json", action="store_true",
                    help="把修正后的时间戳回写到输入 .json（建议与 --fix-overlaps 同用）")
    args = ap.parse_args()

    if not os.path.isfile(args.json_path):
        print(f"文件不存在: {args.json_path}")
        return 1

    with io.open(args.json_path, encoding="utf-8") as f:
        data = json.load(f)

    segments = data.get("segments")
    if not segments:
        print("JSON 里没有 segments 字段")
        return 1

    out_dir = args.out_dir or os.path.dirname(os.path.abspath(args.json_path))
    stem = os.path.basename(args.json_path).rsplit(".", 1)[0]
    formats = [x.strip() for x in args.formats.split(",") if x.strip()]

    print(f"输入       : {args.json_path}")
    print(f"段落数     : {len(segments)}")
    if segments:
        total = segments[-1]["end"]
        print(f"覆盖到     : {int(total//60)}:{int(total%60):02d}")

    # 时间戳重叠修正
    n_fixed = 0
    if args.fix_overlaps:
        print()
        print("[修正] 检查时间戳重叠 ...")
        segments, n_fixed = fix_timestamp_overlaps(segments, verbose=True)
        if n_fixed:
            print(f"[修正] 共修正 {n_fixed} 处重叠")
            if args.write_json:
                data["segments"] = segments
                with io.open(args.json_path, "w", encoding="utf-8",
                             newline="\n") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                print(f"[修正] 已回写 {args.json_path}")
        else:
            print("[修正] 未发现重叠，无需修改")

    print(f"输出目录   : {out_dir}")
    print()

    for fmt in formats:
        out = os.path.join(out_dir, f"{stem}.{fmt}")
        if fmt == "txt":
            content = segments_to_txt(segments)
        elif fmt == "srt":
            content = segments_to_srt(segments)
        else:
            print(f"  ⚠️ 不支持的格式: {fmt}（仅支持 txt / srt）")
            continue
        with io.open(out, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        print(f"  已生成 {fmt:4} {os.path.getsize(out):>9,} 字节  {out}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
