# -*- coding: utf-8 -*-
"""
第一环（转写）的参数与纯逻辑测试。

夹具：
  transcribe  —— transcribe 模块
                 ⚠️ 加载它会执行顶层代码（注册 CUDA DLL 路径 + PyAV 兼容层），
                    但**不加载 Whisper 模型**（模型在 main() 里才实例化）。

对应手搓版 run_tests.py 的「5. 转写脚本的参数与纯逻辑」。
"""
import os
import subprocess
import sys

import pytest


# =====================================================================
# CLI 接口
# =====================================================================
def test_transcribe_help_works():
    """transcribe.py 能作为程序启动，且关键参数齐全。

    这是唯一会真正执行 transcribe.py 顶层代码的测试（跑子进程）。
    它能抓住：argparse 定义写错、顶层 import 出错、重构时误删参数。
    """
    from conftest import SRC
    r = subprocess.run(
        [sys.executable, str(SRC / "transcribe.py"), "--help"],
        capture_output=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, f"--help 退出码 {r.returncode}: {r.stderr[:300]}"

    out = r.stdout or ""
    for opt in ("--vad", "--no-vad", "--probe", "--language",
                "--vad-chunk-sec", "--hallucination-silence-threshold",
                "--out-dir", "--formats"):
        assert opt in out, f"缺少参数 {opt}"


@pytest.mark.parametrize("script", ["transcribe.py", "summarize.py",
                                    "preprocess.py", "scan_lang.py",
                                    "json_to_formats.py"])
def test_scripts_startable(script):
    """所有面向用户的脚本都应能启动并响应 --help。

    参数化后，哪个脚本坏了会单独报告。
    """
    from conftest import SRC
    path = SRC / script
    if not path.is_file():
        pytest.skip(f"{script} 不存在")
    r = subprocess.run(
        [sys.executable, str(path), "--help"],
        capture_output=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, (
        f"{script} --help 退出码 {r.returncode}: {r.stderr[:300]}")


# =====================================================================
# VAD / 时间戳纯逻辑
# =====================================================================
def test_regions_to_clip_timestamps(transcribe):
    """语音区间 → clip_timestamps 字符串的转换正确。

    clip_timestamps 格式: "start1,end1,start2,end2,..."（秒）
    实测确认：用它时输出的时间戳是**原音频坐标**，所以不会破坏时间轴。
    """
    total = 100 * 16000          # 100 秒（采样点）
    regions = [(10 * 16000, 20 * 16000), (50 * 16000, 55 * 16000)]
    cts = transcribe.regions_to_clip_timestamps(regions, total)

    assert cts is not None, "转换结果为 None"
    parts = cts.split(",")
    assert len(parts) == 4, f"应有 4 个数字，实际 {len(parts)}: {cts}"

    vals = [float(x) for x in parts]
    # 实现里加了 0.1s 余量，避免切掉字头
    assert abs(vals[0] - 9.9) < 0.01, f"起点余量不对: {vals[0]}"
    assert abs(vals[1] - 20.1) < 0.01, f"终点余量不对: {vals[1]}"
    # 不应超过总时长
    assert vals[-1] <= 100.0, f"终点越界: {vals[-1]}"
    # 空输入
    assert transcribe.regions_to_clip_timestamps([], total) is None


def test_get_speech_regions_merges(transcribe):
    """分块 VAD 的区间合并逻辑（用合成音频，不依赖真实文件）。

    ★ 背景：faster-whisper 原生 VAD 会把整份音频一次性喂给模型，
    对超长音频（实测 87 分钟）会大面积漏检。本函数改为分块跑再合并，
    实测把语音识别率从 10% 提升到 60%。
    """
    import numpy as np

    # 3 分钟低幅噪声（结构合法性测试，不要求检出语音）
    audio = (np.random.randn(3 * 60 * 16000) * 0.01).astype("float32")
    regions = transcribe.get_speech_regions(audio, chunk_sec=60, verbose=False)

    assert isinstance(regions, list), "返回值应为 list"
    for a, b in regions:
        assert a < b, f"区间起点应小于终点: {a} {b}"
        assert 0 <= a and b <= len(audio), f"区间越界: {a} {b}"


def test_clip_timestamps_output_in_original_coordinates(transcribe):
    """★ 架构约定：clip_timestamps 产出的时间戳必须是原音频坐标。

    这是分块 VAD 能用的前提 —— 若输出的是"拼接后坐标"，
    所有时间戳都会错位，截图对位与多段合并全都失效。

    这里不跑模型（太慢），只验证我们传给模型的区间本身是原坐标。
    """
    total = 200 * 16000
    # 第二个区间刻意放在 150s 处（若实现有拼接偏移，这里会露出来）
    regions = [(150 * 16000, 160 * 16000)]
    cts = transcribe.regions_to_clip_timestamps(regions, total)
    vals = [float(x) for x in cts.split(",")]
    assert abs(vals[0] - 149.9) < 0.01, f"区间被移动了: {vals[0]}"
    assert abs(vals[1] - 160.1) < 0.01, f"区间被移动了: {vals[1]}"
