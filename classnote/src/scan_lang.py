#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
语言分布扫描 —— 从转写稿中识别语言切换点。

用途
----
课堂录音里可能混入整段外语（例：老师插播的英文视频/演讲）。
若转写时用 `--language zh` 强制中文解码，那段外语会被硬解成
"看起来通顺但完全是幻觉"的中文，比重复幻觉更隐蔽。

本工具从 .srt（带时间戳）或 .json（带每段语言）中统计：
  * 各语言区段的起止时间与字数
  * 疑似"外语被硬解成中文"的可疑段落
  * 外语区段的总时长

用法
----
    python scan_lang.py "转写稿.srt"
    python scan_lang.py "转写稿.json"       # 若转录时开了 multilingual，可直接读 lang 字段
    python scan_lang.py "转写稿.txt"
"""
import io
import json
import os
import re
import sys

CJK = re.compile(r"[\u4e00-\u9fff]")
LATIN = re.compile(r"[A-Za-z]")
# 中文转写里常见的"英语被硬解"信号：孤立的英文字母夹杂在中文里
SUSPECT_GLUE = re.compile(r"[\u4e00-\u9fff][A-Za-z]{1,3}[\u4e00-\u9fff]")


def classify(text):
    """返回 'zh' | 'en' | 'mixed' | 'other'。"""
    cjk = len(CJK.findall(text))
    latin = len(LATIN.findall(text))
    total = cjk + latin
    if total == 0:
        return "other", 0.0
    ratio_cjk = cjk / total
    if ratio_cjk >= 0.9:
        return "zh", ratio_cjk
    if ratio_cjk <= 0.1:
        return "en", ratio_cjk
    return "mixed", ratio_cjk


def parse_srt(path):
    """解析 srt -> [(start_sec, end_sec, text)]"""
    with io.open(path, encoding="utf-8") as f:
        raw = f.read()
    blocks = re.split(r"\n\s*\n", raw.strip())
    out = []
    ts = re.compile(r"(\d+):(\d+):([\d.,]+)\s*-->\s*(\d+):(\d+):([\d.,]+)")

    def to_sec(h, m, s):
        return int(h) * 3600 + int(m) * 60 + float(s.replace(",", "."))

    for b in blocks:
        lines = [l for l in b.splitlines() if l.strip()]
        if len(lines) < 2:
            continue
        m = ts.search(b)
        if not m:
            continue
        start = to_sec(m.group(1), m.group(2), m.group(3))
        end = to_sec(m.group(4), m.group(5), m.group(6))
        text = " ".join(lines[1:]).strip()
        out.append((start, end, text))
    return out


def parse_json(path):
    with io.open(path, encoding="utf-8") as f:
        d = json.load(f)
    segs = [(s["start"], s["end"], s["text"], s.get("lang")) for s in d["segments"]]
    meta = {k: v for k, v in d.items() if k != "segments"}
    return segs, meta


def parse_txt(path):
    with io.open(path, encoding="utf-8") as f:
        lines = [l.strip() for l in f if l.strip()]
    return [(i, i + 1, l, None) for i, l in enumerate(lines)]


def hhmmss(sec):
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def main():
    # 用 argparse 而非手工读 sys.argv —— 这样 --help 能正常工作。
    # （实测教训：旧版把 "--help" 当成文件名，报"文件不存在: --help"，
    #   被 tests/test_transcribe.py 的脚本可启动性测试抓出来）
    import argparse

    ap = argparse.ArgumentParser(
        description="扫描转写稿，统计语言分布与外语区段"
                    "（用于发现中英混排内容被硬解成中文的问题）",
        epilog="例：python src/scan_lang.py data/english/transcript/unit1.json",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", nargs="?",
                    help="转写稿路径（.json 优先，也支持 .srt）")
    args = ap.parse_args()

    if not args.path:
        print(__doc__)
        ap.print_help()
        return 1

    path = args.path
    if not os.path.isfile(path):
        print(f"文件不存在: {path}")
        return 1

    print(f"扫描文件: {path}")
    ext = os.path.splitext(path)[1].lower()

    meta = {}
    if ext == ".srt":
        rows = [(s, e, t, None) for s, e, t in parse_srt(path)]
    elif ext == ".json":
        rows, meta = parse_json(path)
    else:
        rows = parse_txt(path)

    if meta:
        print(f"转写语言模式: {meta.get('language_mode', '?')}   "
              f"主语言: {meta.get('language', '?')}")
    print(f"段落数: {len(rows)}")
    print()

    # 逐段分类
    classified = []
    for r in rows:
        start, end, text = r[0], r[1], r[2]
        declared = r[3] if len(r) > 3 else None
        kind, ratio = classify(text)
        classified.append((start, end, text, kind, declared))

    # 合并连续同语言区段
    runs = []
    for start, end, text, kind, declared in classified:
        if runs and runs[-1]["kind"] == kind:
            runs[-1]["end"] = end
            runs[-1]["chars"] += len(text)
            runs[-1]["n"] += 1
            runs[-1]["samples"].append(text)
        else:
            runs.append({"kind": kind, "start": start, "end": end,
                         "chars": len(text), "n": 1, "samples": [text]})

    total_dur = rows[-1][1] if rows else 0
    print("=== 语言区段（按时间顺序）===")
    print(f"{'起止':<24} {'时长':>8} {'段数':>5} {'字数':>7}  语言")
    print("-" * 72)
    for r in runs:
        dur = r["end"] - r["start"]
        span = f"{hhmmss(r['start'])} - {hhmmss(r['end'])}"
        if r["kind"] != "zh" or dur >= 60:
            print(f"{span:<24} {hhmmss(dur):>8} {r['n']:>5} {r['chars']:>7}  {r['kind']}")
    print()

    # 统计
    from collections import defaultdict
    agg = defaultdict(lambda: {"dur": 0.0, "chars": 0, "n": 0})
    for r in runs:
        agg[r["kind"]]["dur"] += r["end"] - r["start"]
        agg[r["kind"]]["chars"] += r["chars"]
        agg[r["kind"]]["n"] += r["n"]

    print("=== 汇总 ===")
    for k in ("zh", "en", "mixed", "other"):
        if k in agg:
            a = agg[k]
            pct = a["dur"] / total_dur * 100 if total_dur else 0
            print(f"  {k:<6} 时长 {hhmmss(a['dur']):>9} ({pct:5.1f}%)  "
                  f"{a['n']:>5} 段  {a['chars']:>7} 字")
    print()

    # 可疑信号：中文里夹孤立英文
    suspect = [(s, e, t) for s, e, t, k, d in classified if SUSPECT_GLUE.search(t)]
    if suspect:
        print(f"=== 可疑段落（中文里夹孤立英文，共 {len(suspect)} 段）===")
        print("这可能是外语被强制按中文解码的痕迹：")
        for s, e, t in suspect[:15]:
            print(f"  [{hhmmss(s)}] {t[:70]}")
        print()

    # 结论建议
    en_dur = agg["en"]["dur"]
    if en_dur > 60:
        print("=" * 72)
        print(f"结论: 检测到约 {hhmmss(en_dur)} 的外语内容。")
        print()
        # 若输入是 json 且带 language_mode，据此给出准确建议
        # （纯文本无法判断原转写用了什么参数，容易误报）
        mode = (meta or {}).get("language_mode")
        if mode == "auto":
            print("说明: 本次转写已使用 --language auto（逐段自动检测语言），")
            print("      因此外语段落以原文语言保留，属于**正常结果**，")
            print("      **无需重新转写**。")
        elif mode:
            print(f"⚠️ 本次转写使用的是 --language {mode}（固定语言）。")
            print("   若该语言不是外语段的语言，那段会被硬解成幻觉。")
            print("   建议改用: --language auto")
        else:
            print("提示: 若转写时用了固定的 --language（如 zh），外语段会被")
            print("      硬解成中文幻觉，建议改用 --language auto 重转。")
            print("      （本报告来自纯文本，无法判断原转写参数；")
            print("        若目录里有 .json 输出，改用 json 扫描可获准确判断）")
        print("=" * 72)
    elif en_dur > 0:
        print(f"说明: 仅有零星外语（{hhmmss(en_dur)}），可能是术语或人名，无需特殊处理。")
    else:
        print("说明: 未检测到成段外语内容。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
