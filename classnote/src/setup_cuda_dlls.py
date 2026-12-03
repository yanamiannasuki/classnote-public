#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
为 ctranslate2 准备 CUDA 运行库（cuBLAS）。

为什么要这么做
--------------
ctranslate2 的 PyPI wheel 在 Windows 上**自带 cudnn64_9.dll**，但**不含 cuBLAS**。
运行时 ctranslate2.dll 通过 LoadLibrary 找 cublas64_12.dll，而 Windows 对
LoadLibrary 的搜索顺序是：exe 目录 -> 系统目录 -> 当前目录 -> PATH（受安全
策略影响），os.add_dll_directory 注册的目录并不总能命中这种延迟加载。

因此最可靠的做法是把 cuBLAS 直接放到 ctranslate2 包目录里 —— 那是
ctranslate2.dll 自己所在的目录，优先级最高。

库的来源：复用本机已装的 PyTorch（cu128 版）自带的 CUDA 12 运行库，
不额外下载、不额外安装。用硬链接优先，失败则复制。

用法:
    python setup_cuda_dlls.py
    python setup_cuda_dlls.py --mode copy     # 强制复制，不用硬链接
"""
import argparse
import os
import shutil
import sys

# ctranslate2 需要但 wheel 里没有的库
NEEDED = [
    "cublas64_12.dll",
    "cublasLt64_12.dll",
]

SOURCE_DIRS = []

# 1) torch 的 lib 目录
#    a) 当前解释器能 import torch → 用它
#    b) 否则看「基础 Python」（创建本 venv 的那个）是否装了 CUDA 版 torch
#    ★ 不要写死某台机器的安装路径
try:
    import importlib.util
    spec = importlib.util.find_spec("torch")
    if spec and spec.origin:
        SOURCE_DIRS.append(os.path.join(os.path.dirname(spec.origin), "lib"))
except Exception:
    pass

_base_prefix = getattr(sys, "base_prefix", None) or getattr(sys, "prefix", "")
if _base_prefix:
    _p = os.path.join(_base_prefix, "Lib", "site-packages", "torch", "lib")
    if os.path.isdir(_p):
        SOURCE_DIRS.append(_p)

# 兜底：用户级 Python 安装（%LOCALAPPDATA%\Programs\Python\Python3xx）
_local_appdata = os.environ.get("LOCALAPPDATA")
if _local_appdata:
    _py_progs = os.path.join(_local_appdata, "Programs", "Python")
    if os.path.isdir(_py_progs):
        for _name in sorted(os.listdir(_py_progs), reverse=True):
            if _name.lower().startswith("python"):
                _p = os.path.join(_py_progs, _name, "Lib", "site-packages",
                                  "torch", "lib")
                if os.path.isdir(_p):
                    SOURCE_DIRS.append(_p)

# 也可用环境变量显式指定 torch 的 lib 目录
_torch_env = os.environ.get("TORCH_LIB")
if _torch_env:
    SOURCE_DIRS.append(_torch_env)

# 2) nvidia-*-cu12 pip 包（若存在）
try:
    import importlib.util as ilu
    for pkg in ("nvidia.cublas",):
        s = ilu.find_spec(pkg)
        if s and s.submodule_search_locations:
            for loc in s.submodule_search_locations:
                SOURCE_DIRS.append(os.path.join(loc, "bin"))
except Exception:
    pass


def find_source(dll_name):
    for d in SOURCE_DIRS:
        if d and os.path.isfile(os.path.join(d, dll_name)):
            return os.path.join(d, dll_name)
    return None


def link_or_copy(src, dst, mode):
    if os.path.exists(dst):
        if os.path.getsize(dst) == os.path.getsize(src):
            return "already"
        os.remove(dst)

    if mode != "copy":
        try:
            os.link(src, dst)   # 硬链接：不占额外空间
            return "hardlink"
        except Exception:
            pass
    shutil.copy2(src, dst)
    return "copy"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["auto", "copy"], default="auto")
    args = ap.parse_args()

    import ctranslate2
    target = os.path.dirname(os.path.abspath(ctranslate2.__file__))
    print(f"ctranslate2 目录: {target}")

    print("搜索来源目录:")
    for d in SOURCE_DIRS:
        print(f"  {'有' if os.path.isdir(d) else '无'}  {d}")
    print()

    ok = True
    for dll in NEEDED:
        src = find_source(dll)
        if not src:
            print(f"  [跳过] {dll} —— 未在来源目录中找到")
            ok = False
            continue
        dst = os.path.join(target, dll)
        try:
            how = link_or_copy(src, dst, args.mode)
            size = os.path.getsize(dst)
            print(f"  [完成] {dll}  {how}  {size:,} 字节")
        except Exception as e:
            print(f"  [失败] {dll}: {type(e).__name__}: {e}")
            ok = False

    print()
    # 报告 ctranslate2 目录最终状态
    print("ctranslate2 目录中的 DLL:")
    for f in sorted(os.listdir(target)):
        if f.lower().endswith(".dll"):
            p = os.path.join(target, f)
            print(f"  {os.path.getsize(p):>12,}  {f}")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
