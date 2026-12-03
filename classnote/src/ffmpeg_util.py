#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""FFmpeg / FFprobe 查找（可移植，不依赖某台机器的绝对路径）。

★ 为什么单独抽一个模块
------------------------------------------------------------------
`transcribe.py`（量音量）和 `preprocess.py`（转码/归一化/切段）
都需要找 FFmpeg。以前两边各写一份候选列表，其中一处还硬编码了
开发者本机的安装路径 —— 别人 clone 下来就找不到。

现在统一走这里，查找顺序：
    1. 环境变量 FFMPEG_DIR / FFMPEG_PATH（最优先，用户可以显式指定）
    2. 系统 PATH（`where ffmpeg` 能找到的都算）
    3. 几个常见安装位置（不含任何用户名）

用法
----
    from ffmpeg_util import find_ffmpeg, find_ffprobe

    ff = find_ffmpeg()          # 找不到返回 None，调用方自行降级
    fp = find_ffprobe()
"""
import os
import shutil

# 常见安装位置（故意不含任何用户目录 —— 想指定自己的路径请设 FFMPEG_DIR）
_COMMON_WIN = [
    r"C:\ffmpeg\bin",
    r"C:\Program Files\ffmpeg\bin",
    r"C:\Program Files (x86)\ffmpeg\bin",
]
_COMMON_POSIX = [
    "/usr/bin",
    "/usr/local/bin",
    "/opt/homebrew/bin",
]

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""


def _env_candidates(name):
    """从 FFMPEG_DIR / FFMPEG_PATH 推导候选路径。"""
    out = []
    env = os.environ.get("FFMPEG_DIR") or os.environ.get("FFMPEG_PATH")
    if not env:
        return out
    # FFMPEG_PATH 可能直接指向可执行文件本身
    if os.path.isfile(env):
        out.append(env)
    out.append(os.path.join(env, name + _EXE_SUFFIX))
    out.append(os.path.join(env, "bin", name + _EXE_SUFFIX))
    return out


def _candidates(name):
    """生成某个可执行文件的候选路径列表（按优先级）。"""
    cands = _env_candidates(name)
    # PATH（交给 shutil.which 处理，这里只占位）
    cands.append(name)
    cands.append(name + _EXE_SUFFIX)
    for d in (_COMMON_WIN if os.name == "nt" else _COMMON_POSIX):
        cands.append(os.path.join(d, name + _EXE_SUFFIX))
    return cands


def find_exe(name):
    """按候选顺序找可执行文件，找不到返回 None。

    参数 name 不带扩展名，例如 "ffmpeg" / "ffprobe"。
    """
    for c in _candidates(name):
        # 不带路径分隔符的交给 PATH 查找
        if os.sep not in c and "/" not in c:
            p = shutil.which(c)
            if p:
                return p
            continue
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def find_ffmpeg():
    return find_exe("ffmpeg")


def find_ffprobe():
    return find_exe("ffprobe")


def require_ffmpeg(hint="需要 FFmpeg 的功能", log=print):
    """找到就返回路径；找不到打印友好提示并返回 None。

    提示里给出三种解决方式，而不是一个错误码 —— 用户看到就知道怎么办。
    """
    p = find_ffmpeg()
    if p:
        return p
    log(f"❌ 未找到 FFmpeg（{hint}需要它）")
    log("   解决方式（任选一种）：")
    log("     1. 安装 FFmpeg 并把它加入系统 PATH")
    log("        Windows: https://www.gyan.dev/ffmpeg/builds/ （下载 release full）")
    log("        macOS:   brew install ffmpeg")
    log("        Linux:   sudo apt install ffmpeg")
    log("     2. 设置环境变量 FFMPEG_DIR 指向 ffmpeg 所在的 bin 目录，例如：")
    log(r"        set FFMPEG_DIR=C:\tools\ffmpeg\bin")
    log("     3. 用 --ffmpeg 参数显式指定可执行文件路径（若该命令支持）")
    return None


if __name__ == "__main__":
    print(f"ffmpeg : {find_ffmpeg()}")
    print(f"ffprobe: {find_ffprobe()}")
