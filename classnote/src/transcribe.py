#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
第一环：语音转文字（faster-whisper + large-v3 + GPU）。

设计要点
--------
* 用 VAD 过滤静音，并按"语音时长"计算速度倍率 —— 否则课堂录音里的
  静音会把倍率算得虚高。
* 逐段实时打印，长音频也能看到进度（segment 是生成器，迭代才真正开始推理）。
* 输出 txt（纯文本）与 srt（字幕），可选 json（带时间戳，便于后续处理）。
* 提示词默认关闭：openai-whisper 时代 --initial_prompt 曾被模型当成音频读出来，
  这里做成默认不传，需要时显式指定。

用法
----
    # 只探测音频信息，不转写
    python transcribe.py --probe "音频.m4a"

    # 转写
    python transcribe.py "音频.m4a" --out-dir "输出目录"

    # 指定模型 / 精度
    python transcribe.py "音频.m4a" --model "路径或名" --compute int8_float16
"""
import argparse
import contextlib
import io
import os
import sys
import tempfile
import time

# ---- 必备前置导入（顺序不能改）----
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dll_paths    # noqa: E402,F401  CUDA DLL 路径注册
import av_compat    # noqa: E402,F401  PyAV 19 兼容层
from ffmpeg_util import find_ffmpeg   # noqa: E402

from faster_whisper import WhisperModel  # noqa: E402

PROJECT = os.path.abspath(os.environ.get("CLASSNOTE_DATA_ROOT") or
                          os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_MODEL = os.path.join(PROJECT, "models", "faster-whisper-large-v3")


def read_course_defaults():
    """读取 courses.yaml 的 `defaults:` 段（只读这一段，不碰课程列表）。

    ★ 为什么要读：`courses.example.yaml` 里早就写了
      `whisper_model` / `compute_type` / `device`，但转写脚本从来没看过它们 ——
      用户照着模板改了却没生效，属于"配置漂移"。
    ★ 为什么不用 YAML 库：本项目坚持零第三方依赖，这里只解析
      `defaults:` 下面那几行 `key: value`，够用且不会有引入依赖的负担。
    ★ 环与环之间保持独立：第一环（转写）不 import 第二环（整理）的模块。
    """
    path = os.path.join(PROJECT, "courses.yaml")
    defaults = {}
    if not os.path.isfile(path):
        return defaults
    try:
        with io.open(path, encoding="utf-8") as fh:
            in_defaults = False
            for raw in fh:
                line = raw.rstrip("\n")
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if not line.startswith((" ", "\t")):
                    # 顶格行：只有 `defaults:` 会打开收集状态
                    in_defaults = stripped.startswith("defaults:")
                    continue
                if not in_defaults or ":" not in stripped:
                    continue
                k, v = stripped.split(":", 1)
                v = v.split("#", 1)[0].strip().strip("'\"")
                if k.strip() and v:
                    defaults[k.strip()] = v
    except (OSError, UnicodeDecodeError) as exc:
        # 配置读不了不能把转写拖死；但要**说出来**，别让用户以为设置生效了
        print("⚠️ courses.yaml 读取失败（%s），改用内置默认配置" % exc,
              file=sys.stderr)
        return {}
    return defaults


def resolve_model(value):
    """把 `whisper_model: large-v3` 这样的名字换算成模型目录。

    已经是路径（含分隔符或已存在）就原样返回，方便用户直接指向自建模型。
    """
    if not value:
        return DEFAULT_MODEL
    if os.sep in value or "/" in value or os.path.isdir(value):
        return value
    return os.path.join(PROJECT, "models", "faster-whisper-" + value)


@contextlib.contextmanager
def atomic_text(path, encoding="utf-8"):
    """原子写文本文件：先写同目录临时文件，成功后再 `os.replace`。

    ★ 为什么必须这样：转写要跑十几分钟，中途崩溃 / 断电 / 被 Ctrl+C
      时如果直接 `open(path, "w")`，会留下一个**看起来完整但内容截断**的产物。
      下游只检查"文件存在"，就会把半截转写稿当成完整的继续处理 ——
      比崩掉更危险。
      临时文件 + 原子替换保证：要么是完整的新文件，要么是原来的状态。
    """
    folder = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".part-", suffix=".tmp", dir=folder)
    fh = os.fdopen(fd, "w", encoding=encoding, newline="\n")
    try:
        yield fh
        fh.flush()
        os.fsync(fh.fileno())
        fh.close()
        fh = None
        os.replace(tmp, path)
    finally:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def human_time(sec):
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def measure_volume(path):
    """用 FFmpeg 的 volumedetect 测量平均/峰值音量。

    为什么需要这一步（实测教训）：
    有的录音平均音量只有 -32.8 dB（手机手持、被座椅遮挡），
    远低于正常录音的 -21 ~ -22 dB。这导致 **VAD 把低音量的讲课声
    误判为静音**，整段讲课内容（实测 6 分 45 秒、1,328 字）被跳过。

    FFmpeg 不可用时返回 None，不影响主流程。
    """
    import re
    import subprocess

    # 可移植查找：环境变量 → PATH → 常见位置（见 ffmpeg_util.py）
    ff = find_ffmpeg()
    if not ff:
        return None
    try:
        r = subprocess.run([ff, "-hide_banner", "-i", path,
                            "-af", "volumedetect", "-f", "null", "-"],
                           capture_output=True, encoding="utf-8",
                           errors="replace", timeout=900)
        out = (r.stderr or "") + (r.stdout or "")
        res = {}
        for k in ("mean_volume", "max_volume"):
            m = re.search(rf"{k}:\s*(-?[\d.]+) dB", out)
            if m:
                res[k] = float(m.group(1))
        return res or None
    except Exception:
        return None


def measure_speech(path):
    """只跑 Silero VAD 测量语音时长，不加载 Whisper 模型。

    VAD 语音时长是估算转写耗时的关键 —— 课堂录音里有大量静音，
    按总时长估算会严重高估。

    思路：解码成 16k 单声道 float32 -> get_speech_timestamps -> 累加片段时长。
    """
    import numpy as np
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import get_speech_timestamps, VadOptions

    t = time.time()
    audio = decode_audio(path, sampling_rate=16000)
    dur = len(audio) / 16000.0
    stamps = get_speech_timestamps(audio, VadOptions())
    speech = sum(s["end"] - s["start"] for s in stamps) / 16000.0
    return dur, speech, len(stamps), time.time() - t


def get_speech_regions(audio, chunk_sec=300, merge_gap_sec=2.0,
                       min_region_sec=0.3, verbose=True):
    """分块跑 VAD，返回语音区间（单位：采样点）。

    ★ 为什么需要这个函数（实测教训）
    ------------------------------------------------------------------
    faster-whisper 的 vad_filter 会把**整份音频一次性**喂给 ONNX VAD 模型：

        speech_probs = model(padded_audio)      # faster_whisper/vad.py

    对超长音频（实测 87 分钟）这会导致**大面积漏检** ——
    某份录音的静音占比被算成 90%，而实际上整份都是语音：

        整份一次性跑:  语音 539s（10%）
        分块跑        :  语音 3148s（60%）   ← 多找回 43.5 分钟

    同一段音频（20:00-24:00）切出来单独跑是 87% 语音，整份跑却是 0%。

    ★ 本函数产出的区间如何使用
    ------------------------------------------------------------------
    结果喂给 transcribe(clip_timestamps=...)。
    已实测确认：**用 clip_timestamps 时输出的时间戳是原音频坐标**，
    因此不会破坏时间轴（符合"任何中间产物都必须保留时间戳"的架构约定）。

    返回 [(start_sample, end_sample), ...]
    """
    from faster_whisper.vad import get_speech_timestamps, VadOptions

    total = len(audio)
    step = int(chunk_sec * 16000)
    regions = []
    t0 = time.time()

    for i in range(0, total, step):
        chunk = audio[i:i + step]
        # 太短的尾块（<1 秒）跳过，VAD 在极短输入上不可靠
        if len(chunk) < 16000:
            continue
        stamps = get_speech_timestamps(chunk, VadOptions())
        for s in stamps:
            regions.append((s["start"] + i, s["end"] + i))

    # 按起点排序并合并邻近区间
    regions.sort()
    gap = int(merge_gap_sec * 16000)
    merged = []
    for a, b in regions:
        if merged and a <= merged[-1][1] + gap:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])

    # 丢弃过短的区间（多半是噪声）
    min_len = int(min_region_sec * 16000)
    merged = [(a, b) for a, b in merged if b - a >= min_len]

    if verbose:
        speech = sum(b - a for a, b in merged) / 16000.0
        print(f"[VAD] 分块检测（每块 {chunk_sec}s）：{len(merged)} 个语音区间，"
              f"语音 {human_time(speech)}（占 {speech/(total/16000)*100:.0f}%）"
              f"  耗时 {time.time()-t0:.1f}s")
    return merged


def regions_to_clip_timestamps(regions, total_samples):
    """把语音区间转成 clip_timestamps 字符串（秒，逗号分隔）。

    clip_timestamps 格式: "start1,end1,start2,end2,..."
    """
    if not regions:
        return None
    parts = []
    total_sec = total_samples / 16000.0
    for a, b in regions:
        st = max(0.0, a / 16000.0 - 0.1)          # 稍留余量，避免切掉字头
        en = min(total_sec, b / 16000.0 + 0.1)
        parts.append(f"{st:.3f}")
        parts.append(f"{en:.3f}")
    return ",".join(parts)


def probe(path, verbose=True):
    """读取音频元信息（如可能，附带 VAD 语音时长）。"""
    import av
    if verbose:
        print(f"文件   : {path}")
        print(f"存在   : {os.path.isfile(path)}")
    if not os.path.isfile(path):
        return None
    if verbose:
        print(f"大小   : {os.path.getsize(path):,} 字节 "
              f"({os.path.getsize(path)/1024/1024:.1f} MB)")
    with av.open(path) as c:
        dur = c.duration / av.time_base if c.duration else 0
        if verbose:
            print(f"时长   : {human_time(dur)}  ({dur:.1f} 秒)")
            for s in c.streams:
                if s.type == "audio":
                    print(f"音频流 : codec={s.codec_context.name} "
                          f"rate={s.codec_context.sample_rate} "
                          f"channels={s.codec_context.channels}")

    # VAD 测量（对长音频较慢，失败不影响主流程）
    try:
        d2, speech, nseg, took = measure_speech(path)
        if verbose and dur > 0:
            print(f"语音时长: {human_time(speech)}  ({speech:.1f} 秒，"
                  f"占 {speech/dur*100:.0f}%，{nseg} 个语音段)  "
                  f"[VAD 测量耗时 {took:.1f}s]")
        if verbose:
            print(f"静音占比: {max(0.0, (dur-speech)/dur*100):.0f}%")
    except Exception as e:
        if verbose:
            print(f"VAD 测量失败(可忽略): {type(e).__name__}: {e}")

    # 音量检测（★ 实测教训：音量过小会让 VAD 漏掉整段讲课内容）
    vol = measure_volume(path)
    if verbose and vol:
        mean = vol.get("mean_volume")
        peak = vol.get("max_volume")
        print(f"平均音量: {mean:.1f} dB   峰值: {peak:.1f} dB")
        if mean is not None and mean < -30:
            print()
            print("  ⚠️ 音量偏小！实测教训：音量过小会让 VAD 把讲课声误判为静音，")
            print("     导致整段内容被跳过（实测有门课因此丢了 6 分 45 秒）。")
            print("  ✅ 建议先做响度归一化再转写：")
            print(f'       python preprocess.py "{os.path.basename(path)}" --loudnorm')
            print("     实测效果：-32.8 dB → -19.6 dB，救回 1,328 字")
    return dur


def validate_vad_consistency(path, verbose=True):
    """对比"整份 VAD"与"分块 VAD"的结果，不一致时报警。

    ★ 为什么需要这个检查（实测教训，且结论被修正过）
    ------------------------------------------------------------------
    某份 1 小时 27 分的录音出现：

        整份 VAD: 语音 8:59（10%）     ← 大面积漏检
        分块 VAD: 语音 52:28（60%）    ← 正常

    当时结论是"整份一次性喂给 ONNX 模型，音频太长导致退化"。

    **但后来的对照实验证伪了这个结论**：
    另一份更长的音频（2:15:01）：
        整份 VAD: 7950s（98%）   分块 VAD: 7983s（99%）  → 仅差 33 秒

    所以"长"不是充分条件 —— 具体原因尚未确定，
    可能与音频内容特征（低音量、混响、连续背景声）有关。

    **因此不再猜测原因，改为直接检测结果**：
    两种方式的语音量若差异明显，说明这份录音处在 VAD 的不可靠区，
    应当提示用户改用 --vad off（不做过滤，确保不漏内容）。

    返回 (whole_sec, chunk_sec, suspicious: bool)
    """
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import get_speech_timestamps, VadOptions

    try:
        audio = decode_audio(path, sampling_rate=16000)
    except Exception as e:
        if verbose:
            print(f"[VAD 一致性检查] 跳过（解码失败: {type(e).__name__}）")
        return None

    total = len(audio) / 16000.0
    whole = get_speech_timestamps(audio, VadOptions())
    whole_sec = sum(s["end"] - s["start"] for s in whole) / 16000.0

    regions = get_speech_regions(audio, verbose=False)
    chunk_sec = sum(b - a for a, b in regions) / 16000.0
    del audio

    suspicious = (chunk_sec - whole_sec) > 120 or \
                 abs(chunk_sec - whole_sec) > max(60, total * 0.05)

    if verbose:
        print(f"VAD 一致性: 整份 {human_time(whole_sec)}（{whole_sec/total*100:.0f}%）"
              f"   vs   分块 {human_time(chunk_sec)}（{chunk_sec/total*100:.0f}%）")
        if suspicious:
            print()
            print("  ⚠️ 两种 VAD 结果差异明显！这份录音处在 VAD 不可靠区。")
            print("     实测教训：某次因此丢了 43.5 分钟的讲课内容，")
            print("     而 --probe 当时显示'静音占比 90%'，看不出问题。")
            print(f"  ✅ 建议改用 --vad off（不做静音过滤，确保内容完整）：")
            print(f'       python transcribe.py "{os.path.basename(path)}" --vad off')
            print("     防幻觉参数独立于 VAD，关掉后仍然生效。")
    return whole_sec, chunk_sec, suspicious


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio", help="音频文件路径")
    ap.add_argument("--model", default=None,
                    help="模型目录或名称。默认取 courses.yaml 的 "
                         "defaults.whisper_model，再退回 models/faster-whisper-large-v3")
    ap.add_argument("--compute", default=None,
                    help="计算精度。默认取 courses.yaml 的 defaults.compute_type，"
                         "再退回 int8_float16")
    ap.add_argument("--device", default=None,
                    help="cuda 或 cpu。默认取 courses.yaml 的 defaults.device，"
                         "再退回 cuda")
    ap.add_argument("--language", default="zh",
                    help="语言代码（如 zh、en）。'auto' = 逐段自动检测语言，"
                         "用于中英混排的课程（含整段外语视频/演讲）")
    ap.add_argument("--beam-size", type=int, default=5)
    ap.add_argument("--temperature", type=float, default=None,
                    help="固定温度。默认不传，改用温度回退阶梯（防重复幻觉）")
    ap.add_argument("--no-temperature-fallback", action="store_true",
                    help="关闭温度回退，强制 temperature=0（会显著增加重复风险）")
    ap.add_argument("--condition-on-previous-text", action="store_true",
                    help="开启跨片段上下文。默认关闭，因为一旦出现重复会跨 chunk 传染")
    ap.add_argument("--repetition-guard", dest="repetition_guard",
                    action="store_true", default=True,
                    help="开启重复检测与惩罚（默认开）")
    ap.add_argument("--no-repetition-guard", dest="repetition_guard",
                    action="store_false")
    ap.add_argument("--vad", choices=["chunked", "whole", "off"], default="chunked",
                    help="VAD 静音过滤模式。"
                         "chunked（默认）= 分块跑 VAD，避免长音频漏检；"
                         "whole = faster-whisper 原生行为（整份一次性跑，长音频会漏检）；"
                         "off = 不做静音过滤")
    ap.add_argument("--vad-chunk-sec", type=int, default=300,
                    help="--vad chunked 的分块长度（秒），默认 300（5 分钟）")
    ap.add_argument("--no-vad", action="store_true",
                    help="[等价于 --vad off] 关闭 VAD 静音过滤")
    ap.add_argument("--hallucination-silence-threshold", type=float, default=2.0,
                    help="静音超过该秒数则跳过幻觉段（0 表示关闭，默认 2.0）")
    ap.add_argument("--initial-prompt", default=None,
                    help="谨慎使用，容易被模型当成音频读出来")
    ap.add_argument("--out-dir", default=None, help="输出目录，默认音频同目录")
    ap.add_argument("--formats", default="txt,srt",
                    help="输出格式，逗号分隔：txt,srt,json")
    ap.add_argument("--probe", action="store_true",
                    help="只探测音频信息（含 VAD 语音时长与一致性检查）")
    ap.add_argument("--no-vad-check", action="store_true",
                    help="跳过 --probe 的 VAD 一致性检查（该检查会多花十几秒）")
    args = ap.parse_args()

    # ---- 配置解析（命令行 > courses.yaml defaults > 内置默认）----
    cdef = read_course_defaults()
    args.model = resolve_model(args.model or cdef.get("whisper_model"))
    args.compute = args.compute or cdef.get("compute_type") or "int8_float16"
    args.device = args.device or cdef.get("device") or "cuda"

    if args.probe:
        probe(args.audio)
        if not args.no_vad_check:
            print()
            print("正在做 VAD 一致性检查（对比整份 vs 分块）...")
            validate_vad_consistency(args.audio)
        return 0

    if not os.path.isfile(args.audio):
        print(f"音频不存在: {args.audio}")
        return 1

    out_dir = args.out_dir or os.path.dirname(os.path.abspath(args.audio))
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(args.audio))[0]

    # 语言模式：auto -> 不指定语言 + multilingual=True，逐段检测语言
    #                适合中英混排（中文课里插入英文演讲）
    #           zh   -> 强制中文，混入的外语会被硬解成中文幻觉
    auto_lang = args.language.strip().lower() in ("auto", "detect", "")

    print("=" * 70)
    print("faster-whisper 转写")
    print("=" * 70)
    try:
        probe(args.audio)
    except Exception as e:
        print(f"[警告] 音频探测失败（不影响转写）: {type(e).__name__}: {e}")
    vad_mode = "off" if args.no_vad else args.vad
    vad_label = {"chunked": f"分块（每块 {args.vad_chunk_sec}s）",
                 "whole": "整份（faster-whisper 原生）",
                 "off": "关闭"}[vad_mode]
    print(f"模型   : {args.model}")
    print(f"精度   : {args.compute}   设备: {args.device}")
    print(f"语言   : {'逐段自动检测 (multilingual)' if auto_lang else args.language}")
    print(f"VAD    : {vad_label}")
    print(f"防重复 : 温度回退={'关' if args.no_temperature_fallback else '开'}"
          f"  重复惩罚={'开' if args.repetition_guard else '关'}"
          f"  跨段上下文={'开' if args.condition_on_previous_text else '关'}")
    print(f"输出   : {out_dir}")
    print("=" * 70)

    # ---- VAD 处理 ----
    # chunked 模式：自己分块跑 VAD，再把语音区间交给 clip_timestamps。
    # 这样既绕开 faster-whisper 对长音频的漏检缺陷，
    # 又保持输出时间戳为原音频坐标（实测确认）。
    clip_timestamps = None
    speech_regions = None
    if vad_mode == "chunked":
        try:
            from faster_whisper.audio import decode_audio
            print("[VAD] 分块检测语音区间 ...")
            _audio = decode_audio(args.audio, sampling_rate=16000)
            speech_regions = get_speech_regions(
                _audio, chunk_sec=args.vad_chunk_sec, verbose=True)
            clip_timestamps = regions_to_clip_timestamps(speech_regions, len(_audio))
            del _audio
            if clip_timestamps is None:
                print("[VAD] 未检出语音区间，回退为不过滤")
                vad_mode = "off"
        except Exception as e:
            print(f"[VAD] 分块检测失败（{type(e).__name__}: {e}），回退整份模式")
            vad_mode = "whole"
        print()

    t_load = time.time()
    model = WhisperModel(args.model, device=args.device,
                         compute_type=args.compute)
    load_elapsed = time.time() - t_load
    print(f"[加载] 模型就绪，耗时 {load_elapsed:.1f}s\n")

    # 组装 transcribe 参数
    kwargs = dict(
        beam_size=args.beam_size,
        condition_on_previous_text=args.condition_on_previous_text,
    )
    # VAD：chunked 用 clip_timestamps（会忽略 vad_filter）；whole 用原生 vad_filter
    if vad_mode == "chunked" and clip_timestamps:
        kwargs["clip_timestamps"] = clip_timestamps
        kwargs["vad_filter"] = False
    else:
        kwargs["vad_filter"] = (vad_mode == "whole")
    if auto_lang:
        kwargs["multilingual"] = True
        kwargs["language_detection_threshold"] = 0.5
        kwargs["language_detection_segments"] = 1
    else:
        kwargs["language"] = args.language
    # 防重复幻觉的关键：温度回退阶梯。
    # 固定 temperature=0 时，一旦解码器进入重复循环就无法逃出，
    # 并会通过 condition_on_previous_text 传染给后续 chunk。
    if args.temperature is not None:
        kwargs["temperature"] = args.temperature
    elif not args.no_temperature_fallback:
        kwargs["temperature"] = [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]
        kwargs["compression_ratio_threshold"] = 2.4
        kwargs["log_prob_threshold"] = -1.0
        kwargs["no_speech_threshold"] = 0.6
    else:
        kwargs["temperature"] = 0.0

    if args.repetition_guard:
        kwargs["repetition_penalty"] = 1.1
        kwargs["no_repeat_ngram_size"] = 3
        kwargs["prompt_reset_on_temperature"] = 0.5

    if args.hallucination_silence_threshold and args.hallucination_silence_threshold > 0:
        kwargs["hallucination_silence_threshold"] = args.hallucination_silence_threshold

    if args.initial_prompt:
        kwargs["initial_prompt"] = args.initial_prompt

    t0 = time.time()
    segments, info = model.transcribe(args.audio, **kwargs)
    print(f"[信息] 语言={info.language} 置信度={info.language_probability:.2f} "
          f"音频时长={human_time(info.duration)}")
    # 注意：dataset_duration_after_vad 字段在传 clip_timestamps 时不可信
    #（实测它会直接返回总时长，因为没走 vad_filter 分支），
    # 所以 chunked 模式下改用我们自己的 speech_regions 计算。
    if vad_mode == "chunked" and speech_regions:
        _speech = sum(b - a for a, b in speech_regions) / 16000.0
        print(f"[信息] VAD 语音时长={human_time(_speech)}"
              f"（分块检测，{len(speech_regions)} 个区间）")
    elif vad_mode == "whole":
        print(f"[信息] VAD 过滤后语音时长={human_time(info.duration_after_vad)}")
    print()

    collected = []
    speech_end = 0.0      # 音频位置（最后一个段的 end）——不是语音量！
    gen_speech = 0.0      # 真正生成的语音时长 = sum(end-start)
    report_every = 60.0   # 秒
    last_report = 0.0

    for seg in segments:
        collected.append(seg)
        speech_end = max(speech_end, seg.end)
        gen_speech += max(0.0, seg.end - seg.start)
        now = time.time() - t0
        if now - last_report >= report_every:
            last_report = now
            pct = (seg.end / info.duration * 100) if info.duration else 0
            realtime = seg.end / now if now else 0
            eta = (info.duration - seg.end) / realtime if realtime else 0
            print(f"[进度] {pct:5.1f}%  音频位置={human_time(seg.end)}  "
                  f"已用={human_time(now)}  实时倍率={realtime:.2f}x  "
                  f"ETA={human_time(eta)}  ({len(collected)} 段)")

    elapsed = time.time() - t0

    # ---- 输出 ----
    formats = [f.strip().lower() for f in args.formats.split(",") if f.strip()]
    written = []

    if "txt" in formats:
        p = os.path.join(out_dir, base + ".txt")
        with atomic_text(p) as fh:
            for seg in collected:
                fh.write(seg.text.strip() + "\n")
        written.append(p)

    if "srt" in formats:
        p = os.path.join(out_dir, base + ".srt")
        with atomic_text(p) as fh:
            for i, seg in enumerate(collected, 1):
                fh.write(f"{i}\n{srt_ts(seg.start)} --> {srt_ts(seg.end)}\n"
                         f"{seg.text.strip()}\n\n")
        written.append(p)

    if "json" in formats:
        import json
        p = os.path.join(out_dir, base + ".json")

        def seg_lang(s):
            # multilingual 模式下每个 segment 带 language 属性
            return getattr(s, "language", None)

        with atomic_text(p) as fh:
            json.dump({
                "audio": os.path.abspath(args.audio),
                "model": args.model,
                "compute_type": args.compute,
                "language_mode": "auto" if auto_lang else args.language,
                "language": info.language,
                "duration": info.duration,
                "duration_after_vad": getattr(info, "duration_after_vad", None),
                "elapsed": elapsed,
                "load_elapsed": load_elapsed,
                "segments": [
                    {"start": s.start, "end": s.end, "text": s.text.strip(),
                     "lang": seg_lang(s)}
                    for s in collected
                ],
            }, fh, ensure_ascii=False, indent=2)
        written.append(p)

    # ---- 统计 ----
    total_chars = sum(len(s.text.strip()) for s in collected)

    # 重复幻觉检测：Whisper 陷入循环时同一句会重复成百上千次
    from collections import Counter
    texts = [s.text.strip() for s in collected if s.text.strip()]
    counts = Counter(texts)
    worst_text, worst_n = ("", 0)
    if counts:
        worst_text, worst_n = counts.most_common(1)[0]
    dup_ratio = (worst_n / len(texts) * 100) if texts else 0

    print()
    print("=" * 70)
    print("完成")
    print("=" * 70)
    print(f"段落数         : {len(collected)}")
    print(f"总字数         : {total_chars:,}")
    print(f"模型加载       : {load_elapsed:.1f}s")
    print(f"转写耗时       : {human_time(elapsed)}  ({elapsed:.1f}s)")
    if elapsed > 0:
        print(f"音频时长       : {human_time(info.duration)}")
        print(f"音频覆盖位置   : {human_time(speech_end)}  (最后一段的结束位置)")
        print(f"实际生成语音   : {human_time(gen_speech)}  (sum(段 end-start))")
        vad_dur = getattr(info, "duration_after_vad", None)
        if vad_dur and abs(vad_dur - info.duration) > 1:
            print(f"VAD 语音时长   : {human_time(vad_dur)}")
        print(f"倍率(音频/耗时): {info.duration/elapsed:.2f}x 实时")
        if gen_speech > 0:
            print(f"倍率(语音/耗时): {gen_speech/elapsed:.2f}x 实时")
        if info.duration > 0:
            print(f"折合 1 小时音频耗时: {3600/ (info.duration/elapsed) / 60:.1f} 分钟")

    print()
    print(f"不同句子数     : {len(counts):,} / {len(texts):,}")
    print(f"最高重复次数   : {worst_n:,} 次 ({dup_ratio:.1f}%)  「{worst_text[:30]}」")

    # 只在样本量足够时才判定，否则短音频会假阳性
    # （例如 4 秒音频只有 2 段，其中 1 段就占 50%）
    MIN_SEGMENTS = 20
    MIN_REPEATS = 5
    if len(texts) < MIN_SEGMENTS:
        print(f"（段落数 {len(texts)} < {MIN_SEGMENTS}，样本太小，跳过重复幻觉判定）")
    elif worst_n >= MIN_REPEATS and dup_ratio >= 30:
        print()
        print("!! 警告：检测到疑似重复幻觉 —— 大量段落是同一句话 !!")
        print("!! 建议：不要传 --temperature 0（会关闭温度回退） !!")
        print("!! 确认 --condition-on-previous-text 未开启，并检查 --hallucination-silence-threshold !!")
    elif worst_n >= MIN_REPEATS and dup_ratio >= 10:
        print()
        print("! 提示：存在一定重复，建议人工检查输出 !")

    print()
    for p in written:
        sz = os.path.getsize(p)
        print(f"输出  {sz:>10,} 字节  {p}")
    return 0


def srt_ts(t):
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


if __name__ == "__main__":
    sys.exit(main())
