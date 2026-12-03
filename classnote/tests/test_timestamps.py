# -*- coding: utf-8 -*-
"""
时间戳契约测试。

★ 为什么时间戳值得专门写测试
----------------------------
"任何中间产物都必须保留时间戳"是本项目的架构约定，它支撑两个功能：
  1. 课堂截图按拍摄时间对回笔记（截图时间 ↔ 段落时间戳）
  2. 多段录音按时间轴合并

这类**架构约定最容易被后续改动悄悄破坏**：它不会让程序崩溃，
只会让某个未来功能突然做不出来。所以必须写成测试。

夹具：
  json_to_formats  —— json_to_formats 模块
  root             —— 项目根 Path

对应手搓版 run_tests.py 的「5b. 时间戳契约」。
"""
import glob
import json

import pytest


# =====================================================================
# SRT 时间格式
# =====================================================================
@pytest.mark.parametrize("sec,expected", [
    (0.0,     "00:00:00,000"),
    (1.5,     "00:00:01,500"),
    (59.999,  "00:00:59,999"),
    (60.0,    "00:01:00,000"),        # 跨分钟
    (3599.0,  "00:59:59,000"),
    (3600.0,  "01:00:00,000"),        # 跨小时
    (3661.25, "01:01:01,250"),
    (5266.8,  "01:27:46,800"),        # 取自一份实测录音的时长
    (-5.0,    "00:00:00,000"),        # 负数夹到 0
])
def test_srt_time_format(json_to_formats, sec, expected):
    """SRT 时间格式必须是 00:00:00,000（逗号而非句点，补零到位）。

    SubRip 规范要求逗号作小数分隔符。写错的话播放器读不出字幕 ——
    而这是"静默失败"：文件照样生成，只是无法使用。
    """
    got = json_to_formats.fmt_srt_time(sec)
    assert got == expected, f"fmt_srt_time({sec}) = {got!r}，期望 {expected!r}"


def test_srt_time_no_ms_overflow(json_to_formats):
    """毫秒四舍五入进位不能产生 ,1000（非法值）。"""
    got = json_to_formats.fmt_srt_time(1.9999)
    assert "1000" not in got, f"毫秒进位错误: {got}"


# =====================================================================
# 段落 → SRT 的转换
# =====================================================================
def test_srt_preserves_segment_times(json_to_formats):
    """段落时间戳经 txt/srt 转换后必须保持原样（不丢、不串位）。"""
    segs = [
        {"start": 0.0,    "end": 3.0,    "text": "第一段"},
        {"start": 3.0,    "end": 5.5,    "text": "第二段"},
        {"start": 100.25, "end": 102.75, "text": "第三段"},
    ]
    srt = json_to_formats.segments_to_srt(segs)

    for s in segs:
        want = (f"{json_to_formats.fmt_srt_time(s['start'])} --> "
                f"{json_to_formats.fmt_srt_time(s['end'])}")
        assert want in srt, f"srt 缺少时间段 {want}"

    for i in range(1, len(segs) + 1):
        assert f"\n{i}\n" in "\n" + srt, f"缺少序号 {i}"

    for s in segs:
        assert s["text"] in srt, f"srt 缺少文本 {s['text']}"

    assert srt.count("-->") == len(segs), (
        f"srt 段数 {srt.count('-->')} ≠ 输入 {len(segs)}")


# =====================================================================
# 真实转写稿的不变量
# =====================================================================
def _transcript_jsons(root):
    """找出所有转写稿 .json。

    ★ 2026-10-16 起转写稿在项目根的 transcripts/<课程>/ 下
      （搬出 data/ 是为了让 Obsidian 库干净）。
      同时兼容旧位置 data/<课程>/transcript/。
    """
    pats = [str(root / "transcripts" / "*" / "*.json"),
            str(root / "data" / "*" / "transcript" / "*.json")]
    out = []
    for p in pats:
        out += glob.glob(p)
    return sorted(set(out))


def test_timestamps_monotonic_in_real_transcript(root):
    """真实转写稿的时间戳必须单调递增、不重叠。

    这是最基本的健全性检查：若时间戳乱序或重叠，
    说明转写/后处理环节出了问题（截图对位会全错）。
    """
    problems = []
    checked = 0
    for path in _transcript_jsons(root):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        segs = data.get("segments") or []
        if not segs:
            continue
        checked += 1
        prev_end = -1.0
        for i, s in enumerate(segs):
            if "start" not in s or "end" not in s:
                problems.append(f"{i}: 缺时间字段")
                break
            if s["end"] < s["start"]:
                problems.append(f"{i}: end<start")
                break
            if s["start"] < prev_end - 0.001:
                problems.append(
                    f"段{i} 时间倒流 (start {s['start']} < 前段 end {prev_end})")
                break
            prev_end = s["end"]
        if problems:
            problems[-1] = f"{path.split('transcript')[-1]}: {problems[-1]}"

    assert not problems, "时间戳异常: " + "; ".join(problems[:4])
    if checked == 0:
        pytest.skip("未找到转写稿")
    return None


def test_three_formats_consistent(root):
    """同一讲次的 txt / srt / json 段落数必须一致。

    ★ 实测踩过：某次只输出了 txt+json，srt 是更早那版（1618 段 vs 1111 段），
    三种格式不一致。若拿了错的 srt 去对截图，时间轴就会整体偏掉。
    """
    import os
    problems, checked = [], 0
    for jpath in _transcript_jsons(root):
        stem = jpath[:-5]
        tpath, spath = stem + ".txt", stem + ".srt"
        if not (os.path.isfile(tpath) and os.path.isfile(spath)):
            continue                      # 只检查三种齐全的
        with open(jpath, encoding="utf-8") as f:
            n_json = len(json.load(f).get("segments") or [])
        with open(spath, encoding="utf-8") as f:
            n_srt = f.read().count("-->")
        with open(tpath, encoding="utf-8") as f:
            n_txt = len([l for l in f.read().splitlines() if l.strip()])
        checked += 1
        if not (n_json == n_srt == n_txt):
            problems.append(
                f"{os.path.basename(stem)}: json={n_json} srt={n_srt} txt={n_txt}")
    assert not problems, "三种格式不同步: " + "; ".join(problems[:4])
    if checked == 0:
        pytest.skip("未找到齐全的三种格式")


def test_json_carries_full_precision_timestamps(root):
    """JSON 必须保留完整精度的时间戳（SRT 只有毫秒，会损失精度）。

    这也是为什么 .json 是最重要的中间产物：
      - txt 完全没有时间戳
      - srt 精度到毫秒，且是给人看的格式
      - json 保留原始浮点时间戳，供程序使用
    """
    paths = _transcript_jsons(root)
    if not paths:
        pytest.skip("未找到转写稿")
    for jpath in paths:
        with open(jpath, encoding="utf-8") as f:
            data = json.load(f)
        segs = data.get("segments") or []
        if not segs:
            continue
        s = segs[0]
        assert isinstance(s.get("start"), (int, float)), "start 不是数值"
        assert isinstance(s.get("end"), (int, float)), "end 不是数值"
        assert "duration" in data, "缺少 duration 字段"


# =====================================================================
# 重叠修正函数
# =====================================================================
def test_fix_timestamp_overlaps(json_to_formats):
    """时间戳重叠修正：要修好重叠，且**一个字的文本都不能改**。

    夹具取自某次实测暴露的问题：
        段1: [2210.82 → 2240.80]  "谢谢大家"   ← 30 秒，实际约 2 秒
        段2: [2214.64 → 2217.72]  下一句
    两句文本承接，但时间戳重叠 26 秒。

    注意：段1 的 end 远超其后的段落起点，因此其后所有落在该区间的段落
    都属于"重叠组"，会被一起重新分配时间 —— **这是正确行为**。
    """
    segs = [
        {"start": 0.0,     "end": 2.0,     "text": "正常段落"},
        {"start": 2210.82, "end": 2240.80, "text": "谢谢大家"},
        {"start": 2214.64, "end": 2217.72, "text": "还是去找一场还不老的仙草去了"},
        {"start": 2217.72, "end": 2220.74, "text": "所以戴耀龙把自己捅成居符"},
        {"start": 2221.0,  "end": 2223.0,  "text": "之后的正常段落"},
    ]
    texts_before = [s["text"] for s in segs]
    span_before = (segs[1]["start"], max(s["end"] for s in segs[1:]))

    fixed, n = json_to_formats.fix_timestamp_overlaps(segs)

    assert n >= 1, f"应修正至少 1 处重叠，实际 {n}"

    # ★ 文本必须逐字不变
    assert [s["text"] for s in fixed] == texts_before, "文本被改动了"

    # ★ 不能修改调用方传入的原对象
    assert segs[1]["end"] == 2240.80, f"原对象被修改: {segs[1]['end']}"

    assert len(fixed) == len(segs), "段数被改变"

    for i in range(1, len(fixed)):
        assert fixed[i]["start"] >= fixed[i - 1]["end"] - 0.001, f"段{i} 仍重叠"
    for i, s in enumerate(fixed):
        assert s["end"] > s["start"], f"段{i} end<=start"

    # 重叠组之外（第 0 段）不应被波及
    assert fixed[0] == segs[0], "重叠组之外的段落被无谓改动"

    # 组的整体时间范围应保持不变（只是内部重新分配）
    span_after = (fixed[1]["start"], max(s["end"] for s in fixed[1:]))
    assert abs(span_after[0] - span_before[0]) < 0.01
    assert abs(span_after[1] - span_before[1]) < 0.01


def test_fix_timestamp_overlaps_group_boundary(json_to_formats):
    """★ 重叠组边界：只包含真正重叠的段，不能波及后面的正常段。

    这是实测踩过的实现 bug：用"组内最大 end"一路吞掉后续段落，
    导致紧跟其后的正常段落被无辜改动。
    """
    segs = [
        {"start": 0.0,  "end": 5.0,  "text": "正常段"},
        {"start": 5.0,  "end": 20.0, "text": "过长的段"},           # end 偏大
        {"start": 10.0, "end": 12.0, "text": "重叠段"},             # 10<20 → 组内
        {"start": 20.0, "end": 25.0, "text": "紧随其后的正常段"},    # 20>=20 → 组外
        {"start": 25.0, "end": 30.0, "text": "更后面的段"},
    ]
    fixed, n = json_to_formats.fix_timestamp_overlaps(segs)

    assert n == 1, f"应只发现 1 处重叠组，实际 {n}"
    assert fixed[3] == segs[3], f"组外段 3 被改动: {fixed[3]}"
    assert fixed[4] == segs[4], f"组外段 4 被改动: {fixed[4]}"
    assert fixed[2]["start"] >= fixed[1]["end"] - 0.001, "组内仍重叠"
    assert fixed[2]["end"] <= segs[3]["start"] + 0.001, "修正后越界"


def test_fix_timestamp_overlaps_no_op_on_clean(json_to_formats):
    """没有重叠时，修正函数必须是"无操作"（不能乱动正常数据）。"""
    segs = [
        {"start": 0.0, "end": 2.0, "text": "第一句"},
        {"start": 2.0, "end": 4.5, "text": "第二句"},
        {"start": 4.5, "end": 6.0, "text": "第三句"},
    ]
    fixed, n = json_to_formats.fix_timestamp_overlaps(segs)
    assert n == 0, f"干净数据不应报告修正，实际 {n}"
    assert fixed == segs, "干净数据被改动了"
