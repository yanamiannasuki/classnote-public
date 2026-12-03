#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
第一环前置：用 FFmpeg 对录音做预处理，提高 Whisper 的识别效果。

为什么要这一步
--------------
faster-whisper 用 PyAV 解码（**不需要外部 FFmpeg**），所以普通录音可以直接转写。
但在这些情况下，先预处理能明显改善效果：

  * 开头/结尾有长静音 —— 可能触发 Whisper 的幻觉，或让提示词被"读"出来
  * 音量过小或忽大忽小 —— 直接影响识别准确率
  * 背景噪音大（教室风扇、走廊、桌椅声）—— 降噪后有改善
  * 格式冷门（wma / amr / opus）—— 统一转成 16kHz 单声道 wav 最稳
  * 只想转写其中一段（如第 30–90 分钟）

常用参数组合
------------
  --trim-silence      去掉开头/结尾静音（最常用，几乎无损）
  --loudnorm          响度标准化到 -16 LUFS（音量小时很有用）
  --denoise           轻量降噪（高通滤波，去掉低频轰隆声）
  --to-wav            转 16kHz 单声道 wav（兼容性最好）
  --cut 30:90         只保留第 30 到 90 分钟
  --all               以上全开（除 --cut）

用法
----
    # 先看音频信息，判断需不需要处理
    python preprocess.py --probe "录音.m4a"

    # 只去静音（最常用）
    python preprocess.py "录音.m4a" --trim-silence

    # 去静音 + 响度标准化
    python preprocess.py "录音.m4a" --trim-silence --loudnorm

    # 只取第 30–90 分钟并转 wav
    python preprocess.py "录音.m4a" --cut 30:90 --to-wav

    # 组合预设
    python preprocess.py "录音.m4a" --all
"""
import argparse
import io
import os
import shutil
import subprocess
import sys
import time

# FFmpeg 查找统一交给 ffmpeg_util（查找顺序：FFMPEG_DIR/FFMPEG_PATH → PATH → 常见位置）
# ★ 这里不再重复实现候选列表，避免两处逻辑不一致。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ffmpeg_util import find_ffmpeg, find_ffprobe, require_ffmpeg  # noqa: E402


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def run(args, timeout=3600):
    """执行命令，返回 (returncode, stdout, stderr)。"""
    r = subprocess.run(args, capture_output=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    return r.returncode, r.stdout or "", r.stderr or ""


def probe(ffprobe, path):
    """读取音频信息。"""
    code, out, err = run([
        ffprobe, "-v", "error",
        "-show_entries", "format=duration,size,bit_rate,format_name",
        "-show_entries", "stream=codec_name,sample_rate,channels,channel_layout",
        "-select_streams", "a:0",
        "-of", "default=noprint_wrappers=1",
        path,
    ])
    info = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()
    return info


def hhmmss(sec):
    sec = float(sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:04.1f}" if h else f"{m}:{s:04.1f}"


def build_filter(args):
    """按选项拼装 FFmpeg 滤镜链。"""
    chain = []

    if args.cut:
        # 裁剪不放在滤镜里，用 -ss/-to 更高效（见 main）
        pass

    if args.denoise:
        # 高通滤波去掉低频轰隆声（风扇、空调、桌椅震动）
        chain.append("highpass=f=80")
        # 轻度降噪：afftdn 是频域降噪，nr 越小越保守
        chain.append("afftdn=nr=12:nf=-25")

    if args.loudnorm:
        # EBU R128 响度标准化，目标 -16 LUFS（适合语音）
        chain.append("loudnorm=I=-16:TP=-1.5:LRA=11")

    if args.trim_silence:
        # 去掉开头静音（阈值 -40dB，最短 0.5 秒）
        # 放在链首，先剪静音再做其它处理
        chain.insert(0, "silenceremove=start_periods=1:start_silence=0.2"
                        ":start_threshold=-45dB:detection=peak")
        # 再去掉结尾静音
        chain.append("areverse")
        chain.append("silenceremove=start_periods=1:start_silence=0.2"
                     ":start_threshold=-45dB:detection=peak")
        chain.append("areverse")

    return ",".join(chain)


def main():
    ap = argparse.ArgumentParser(
        description="用 FFmpeg 预处理录音，提高 Whisper 识别效果")
    ap.add_argument("audio", help="输入音频文件")
    ap.add_argument("--probe", action="store_true",
                    help="只显示音频信息与建议，不做处理")
    ap.add_argument("--out", default=None, help="输出文件，默认自动命名")
    ap.add_argument("--trim-silence", action="store_true",
                    help="去掉开头与结尾的静音")
    ap.add_argument("--loudnorm", action="store_true",
                    help="响度标准化到 -16 LUFS")
    ap.add_argument("--denoise", action="store_true",
                    help="高通滤波 + 轻度频域降噪")
    ap.add_argument("--to-wav", action="store_true",
                    help="输出为 16kHz 单声道 wav")
    ap.add_argument("--cut", default=None, metavar="START:END",
                    help="只保留该时间段，单位分钟。例：--cut 30:90")
    ap.add_argument("--all", action="store_true",
                    help="预设：去静音 + 响度标准化 + 降噪")
    args = ap.parse_args()

    ffmpeg = require_ffmpeg("音频预处理", log=log)
    ffprobe = find_ffprobe()
    if not ffmpeg or not ffprobe:
        if ffmpeg and not ffprobe:
            log("❌ 找到了 ffmpeg 但缺 ffprobe（两者通常一起安装）")
        return 1

    if not os.path.isfile(args.audio):
        log(f"❌ 音频不存在: {args.audio}")
        return 1

    if args.all:
        args.trim_silence = True
        args.loudnorm = True
        args.denoise = True

    # ---- 探测 ----
    info = probe(ffprobe, args.audio)
    dur = float(info.get("duration", 0) or 0)
    size = int(info.get("size", 0) or os.path.getsize(args.audio))

    log("=" * 66)
    log("音频预处理（FFmpeg）")
    log("=" * 66)
    log(f"输入文件   : {args.audio}")
    log(f"文件大小   : {size:,} 字节 ({size/1024/1024:.1f} MB)")
    log(f"格式       : {info.get('format_name','?')}")
    log(f"时长       : {hhmmss(dur)}  ({dur:.1f} 秒)")
    log(f"编码       : {info.get('codec_name','?')}  "
        f"{info.get('sample_rate','?')} Hz  "
        f"{info.get('channels','?')} 声道 ({info.get('channel_layout','?')})")
    log(f"码率       : {info.get('bit_rate','?')} bps")
    log("")

    if args.probe:
        log("── 是否需要预处理？参考建议 ──")
        sr = int(info.get("sample_rate", 0) or 0)
        ch = int(info.get("channels", 0) or 0)
        bitrate = int(info.get("bit_rate", 0) or 0)

        tips = []
        if ch > 1:
            tips.append("多声道：Whisper 会混合为单声道，一般无需处理；"
                        "若只有一路有人声，建议 --to-wav 前先确认")
        if sr and sr != 16000:
            tips.append(f"采样率 {sr} Hz（Whisper 内部会重采样到 16000），"
                        f"通常无需处理")
        if bitrate and bitrate < 48000:
            tips.append(f"码率偏低（{bitrate} bps），音质可能影响识别；"
                        f"预处理无法提升音质，但可 --loudnorm 补偿音量")

        # 检测开头静音
        code, out, err = run([
            ffmpeg, "-hide_banner", "-i", args.audio,
            "-af", "silencedetect=noise=-45dB:d=0.5",
            "-f", "null", "-",
        ], timeout=600)
        starts = [float(x) for x in
                  __import__("re").findall(r"silence_start: ([\d.]+)", err)]
        ends = [float(x) for x in
                __import__("re").findall(r"silence_end: ([\d.]+)", err)]
        if starts and starts[0] < 0.01:
            tips.append(f"★ 开头有静音（约 {ends[0]:.1f} 秒）→ "
                        f"建议加 --trim-silence")
        if len(starts) > 3:
            tips.append(f"检测到 {len(starts)} 段静音 → 可考虑 --trim-silence")

        if tips:
            for t in tips:
                log(f"  · {t}")
        else:
            log("  · 未发现明显问题，可直接用它转写")
        log("")
        log("可直接转写，无需预处理。若想优化，常用组合：")
        log(f'  --trim-silence --loudnorm')
        return 0

    # ---- 输出路径 ----
    base = os.path.splitext(os.path.basename(args.audio))[0]
    src_dir = os.path.dirname(os.path.abspath(args.audio))
    if args.out:
        out = args.out
    else:
        ext = ".wav" if args.to_wav else os.path.splitext(args.audio)[1]
        tags = []
        if args.cut:
            tags.append("cut" + args.cut.replace(":", "-"))
        if args.trim_silence:
            tags.append("trim")
        if args.loudnorm:
            tags.append("loud")
        if args.denoise:
            tags.append("denoise")
        suffix = "_" + "_".join(tags) if tags else "_pre"
        out = os.path.join(src_dir, base + suffix + ext)

    # ---- 构建命令 ----
    cmd = [ffmpeg, "-hide_banner", "-y", "-i", args.audio]

    # 裁剪用 -ss/-to（输入侧），比滤镜高效
    if args.cut:
        try:
            a, b = args.cut.split(":")
            start_min, end_min = float(a), float(b)
        except Exception:
            log("❌ --cut 格式错误，应为 START:END（分钟），例如 30:90")
            return 1
        if end_min <= start_min:
            log("❌ --cut 的 END 必须大于 START")
            return 1
        # -ss 放在 -i 之后：精确裁剪（会解码，稍慢但准确）
        cmd += ["-ss", str(start_min * 60), "-to", str(end_min * 60)]
        log(f"裁剪       : 第 {start_min:g} 分钟 到 第 {end_min:g} 分钟 "
            f"（时长 {end_min-start_min:g} 分钟）")

    filt = build_filter(args)
    if filt:
        cmd += ["-af", filt]
        log(f"滤镜链     : {filt}")

    # 输出参数
    if args.to_wav:
        cmd += ["-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le"]
        log("输出格式   : 16kHz 单声道 wav (pcm_s16le)")
    else:
        # 保持原编码类型时统一用 aac/mp3 的稳妥参数
        cmd += ["-c:a", "aac", "-b:a", "128k"]
        log("输出格式   : 保持原容器，AAC 128k")

    cmd.append(out)

    log("")
    log("正在处理 ...")
    t0 = time.time()
    code, sout, serr = run(cmd, timeout=7200)
    elapsed = time.time() - t0

    if code != 0 or not os.path.isfile(out):
        log(f"❌ 处理失败 (exit={code})")
        tail = "\n".join(serr.strip().splitlines()[-12:])
        log(tail)
        return 1

    new_size = os.path.getsize(out)
    new_info = probe(ffprobe, out)
    new_dur = float(new_info.get("duration", 0) or 0)

    log("")
    log("=" * 66)
    log("完成")
    log("=" * 66)
    log(f"耗时       : {elapsed:.1f} 秒")
    log(f"输出文件   : {out}")
    log(f"输出大小   : {new_size:,} 字节 ({new_size/1024/1024:.1f} MB)")
    log(f"输出时长   : {hhmmss(new_dur)}")
    if dur and new_dur:
        log(f"时长变化   : {dur:.1f}s → {new_dur:.1f}s "
            f"({new_dur-dur:+.1f}s)")
    log("")
    log("下一步：用这个文件去转写")
    log(f'  python transcribe.py "{out}"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
