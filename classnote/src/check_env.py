#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
第一环冒烟测试：验证 faster-whisper 能否在 GPU 上真实推理。

关键点：ctranslate2.get_cuda_device_count() 返回 1 只说明能看到显卡，
不代表 cuDNN 9 就绪。只有真正跑一次推理才能确认。

用法:
    python check_env.py                      # 自动找 samples/ 下的音频
    python check_env.py "音频路径"            # 指定音频
    python check_env.py --no-audio           # 只查环境，不做推理

关于测试音频
------------
不指定时，脚本会在项目根的 ``samples/`` 目录里找一个音频文件。
``samples/`` 里没有文件也没关系 —— 会跳过推理那一步（其余检查照做）。
你自己录的、或任何公开的短音频都可以放进去。
"""
import os
import sys
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_DIR = os.path.join(PROJECT, "models", "faster-whisper-large-v3")

# 测试音频的搜索目录与扩展名（不含任何本机绝对路径）
SAMPLE_DIR = os.path.join(PROJECT, "samples")
AUDIO_EXTS = (".m4a", ".mp3", ".wav", ".flac", ".aac", ".ogg", ".opus", ".mp4")


def find_sample_audio():
    """在 samples/ 里找一个音频文件；没有就返回空字符串。"""
    if not os.path.isdir(SAMPLE_DIR):
        return ""
    for name in sorted(os.listdir(SAMPLE_DIR)):
        if name.lower().endswith(AUDIO_EXTS):
            return os.path.join(SAMPLE_DIR, name)
    return ""


DEFAULT_AUDIO = find_sample_audio()

# PyAV 19 兼容层 + CUDA DLL 路径：必须在 import faster_whisper / av 之前生效
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dll_paths   # noqa: E402,F401
import av_compat   # noqa: E402,F401

print("=" * 64)
print("faster-whisper 环境体检")
print("=" * 64)

# ---- 1. 依赖版本 ----
try:
    import ctranslate2
    print(f"[1] ctranslate2      : {ctranslate2.__version__}")
except Exception as e:
    print(f"[1] ctranslate2 导入失败: {type(e).__name__}: {e}")
    sys.exit(1)

try:
    import faster_whisper
    print(f"    faster_whisper   : {getattr(faster_whisper, '__version__', '?')}")
except Exception as e:
    print(f"    faster_whisper 导入失败: {type(e).__name__}: {e}")
    sys.exit(1)

try:
    import av
    print(f"    PyAV             : {av.__version__}")
except Exception as e:
    print(f"    PyAV 导入失败: {type(e).__name__}: {e}")

print(f"    CUDA 设备数      : {ctranslate2.get_cuda_device_count()}")
print("    DLL 路径注册     :")
print(dll_paths.report())

# ---- 2. 模型目录 ----
print()
if len(sys.argv) > 1 and sys.argv[1] == "--no-audio":
    audio = ""
elif len(sys.argv) > 1:
    audio = sys.argv[1]
else:
    audio = DEFAULT_AUDIO
print(f"[2] 模型目录         : {MODEL_DIR}")
print(f"    存在             : {os.path.isdir(MODEL_DIR)}")
binp = os.path.join(MODEL_DIR, "model.bin")
if os.path.isfile(binp):
    print(f"    model.bin        : {os.path.getsize(binp):,} 字节")
if audio:
    print(f"    测试音频         : {audio}")
    print(f"    音频存在         : {os.path.isfile(audio)}")
else:
    print("    测试音频         : （未提供）")
    print(f"    提示             : 把任意短音频放到 {SAMPLE_DIR}\\ 下，")
    print("                       或用参数指定路径，就能做真实推理测试")

if not os.path.isdir(MODEL_DIR):
    print("\n模型目录不存在，先跑 download_model.py")
    sys.exit(1)

# ---- 3. 加载模型（GPU + int8_float16）----
print()
print("[3] 加载模型 device=cuda compute_type=int8_float16 ...")
t0 = time.time()
try:
    from faster_whisper import WhisperModel
    model = WhisperModel(MODEL_DIR, device="cuda", compute_type="int8_float16")
    print(f"    加载成功，耗时 {time.time()-t0:.1f}s")
except Exception as e:
    print(f"    加载失败: {type(e).__name__}: {e}")
    print("\n>>> 这一步失败通常意味着 cuDNN 9 缺失。")
    print(">>> 备选：改用 device='cpu' compute_type='int8'（慢但可用），")
    print(">>> 或回退到已验证可用的 openai-whisper。")
    sys.exit(2)

# ---- 4. 真实推理 ----
if not os.path.isfile(audio):
    print("\n音频不存在，跳过推理测试")
    sys.exit(0)

print()
print("[4] 真实推理测试（这是 cuDNN 的最终验证）...")
t0 = time.time()
try:
    segments, info = model.transcribe(
        audio,
        language="zh",
        beam_size=5,
        temperature=0,
        vad_filter=True,
    )
    print(f"    语言检测   : {info.language} (概率 {info.language_probability:.2f})")
    print(f"    音频时长   : {info.duration:.1f}s")
    segs = []
    for s in segments:
        segs.append(s)
        if len(segs) <= 5:
            print(f"    [{s.start:6.2f} -> {s.end:6.2f}] {s.text.strip()}")
    elapsed = time.time() - t0
    print()
    print(f"    共 {len(segs)} 段，推理耗时 {elapsed:.1f}s")
    if info.duration > 0:
        print(f"    速度倍率   : {info.duration/elapsed:.2f}x 实时")
    print()
    print("=" * 64)
    print("结果: GPU 推理成功，cuDNN 就绪，第一环可用")
    print("=" * 64)
except Exception as e:
    print(f"    推理失败: {type(e).__name__}: {e}")
    print("\n>>> ctranslate2 能看到 GPU 但推理失败 —— 典型 cuDNN 9 缺失症状。")
    sys.exit(3)
