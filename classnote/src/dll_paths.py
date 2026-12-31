#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
CUDA DLL 路径注册。

背景
----
faster-whisper 的 GPU 推理依赖 ctranslate2，而 ctranslate2 需要：
  * cuBLAS for CUDA 12
  * cuDNN 9 for CUDA 12

这些库在 PyTorch 的 wheel 里是**自带的**（``torch/lib/`` 目录下），但 Python 3.8+
在 Windows 上不再使用 PATH 查找扩展模块的依赖 DLL（受限于 DLL 搜索路径安全策略），
必须显式调用 os.add_dll_directory()，或者把 DLL 放到可被搜索到的目录。

实测 torch/lib 内容：
    cublas64_12.dll (108MB), cublasLt64_12.dll (643MB),
    cudnn64_9.dll, cudnn_ops64_9.dll (100MB), cudnn_adv64_9.dll (256MB), ...

用法
----
在任何使用 ctranslate2 / faster-whisper 的脚本最前面：

    import dll_paths   # noqa: F401

必须在 import ctranslate2 之前调用才有效。
"""
import os
import sys

# 找 torch 的 lib 目录。优先当前解释器（venv 内可能自带 torch），
# 回退到系统 Python 的 site-packages。
_CANDIDATES = []

try:
    import importlib.util
    _spec = importlib.util.find_spec("torch")
    if _spec and _spec.origin:
        _CANDIDATES.append(
            os.path.join(os.path.dirname(_spec.origin), "lib")
        )
except Exception:
    pass

# 若「基础 Python」（创建本 venv 的那个）装了 CUDA 版 torch，它自带 cuBLAS/cuDNN。
# ★ 不要写死某台机器的安装路径 —— 用 sys.base_prefix 推导：
#   在 venv 里运行时，base_prefix 就是基础 Python 的安装目录。
_base_prefix = getattr(sys, "base_prefix", None) or getattr(sys, "prefix", "")
if _base_prefix:
    _CANDIDATES.append(
        os.path.join(_base_prefix, "Lib", "site-packages", "torch", "lib")
    )

# 兜底 1：用户级安装（%LOCALAPPDATA%\Programs\Python\Python3xx）
_local_appdata = os.environ.get("LOCALAPPDATA")
if _local_appdata:
    _py_progs = os.path.join(_local_appdata, "Programs", "Python")
    if os.path.isdir(_py_progs):
        for _name in sorted(os.listdir(_py_progs), reverse=True):
            if _name.lower().startswith("python"):
                _CANDIDATES.append(
                    os.path.join(_py_progs, _name, "Lib", "site-packages",
                                 "torch", "lib")
                )

# 兜底 2：环境变量 TORCH_LIB（想显式指过去时用）
_torch_env = os.environ.get("TORCH_LIB")
if _torch_env:
    _CANDIDATES.append(_torch_env)

# 兜底 2b：GPU 运行包（G2 Addon）目录 <portable>/runtime/cuda-lib。
# 与 jobs._cuda_dll_candidates() 共用同一环境变量名；gpu_addon.activate() 负责设置。
_addon_env = os.environ.get("CLASSNOTE_CUDA_LIB_DIR")
if _addon_env:
    _CANDIDATES.append(_addon_env)

# 备选：真装了 nvidia-*-cu12 pip 包时的位置
try:
    import importlib.util as _ilu
    for _pkg, _sub in (("nvidia.cublas", "bin"), ("nvidia.cudnn", "bin")):
        _s = _ilu.find_spec(_pkg)
        if _s and _s.submodule_search_locations:
            for _loc in _s.submodule_search_locations:
                _CANDIDATES.append(os.path.join(_loc, _sub))
except Exception:
    pass


REGISTERED = []
PRELOADED = []
_MISSING = []


def _register():
    if not hasattr(os, "add_dll_directory"):
        # 非 Windows 或老版本 Python，无需处理
        return
    for path in _CANDIDATES:
        if not path or not os.path.isdir(path):
            continue
        if path in REGISTERED:
            continue
        try:
            os.add_dll_directory(path)
            REGISTERED.append(path)
        except Exception as e:
            _MISSING.append(f"{path} -> {type(e).__name__}: {e}")


def _preload():
    """把 cuBLAS / cuDNN 预加载进进程。

    ctranslate2 的 _ext 在真正推理时用 LoadLibrary("cublas64_12.dll") 按模块名
    查找，仅靠 os.add_dll_directory 注册目录并不够（实测会报
    “Library cublas64_12.dll is not found or cannot be loaded”）。
    这里按优先级找出同时含 cublas64_12.dll 与 cudnn64_9.dll 的目录，
    用完整路径先 CDLL 一次；之后 ctranslate2 按名称加载即可复用已载入的模块。
    优先使用 CLASSNOTE_CUDA_LIB_DIR 指向的 GPU 运行包（G2 Addon）目录。
    """
    if not hasattr(os, "add_dll_directory"):
        return
    try:
        import ctypes
    except Exception:
        return
    dirs = []
    addon = os.environ.get("CLASSNOTE_CUDA_LIB_DIR")
    if addon:
        dirs.append(addon)
    dirs.extend(_CANDIDATES)
    loaded = {}
    for path in dict.fromkeys(dirs):
        if not path or not os.path.isdir(path):
            continue
        if not all(os.path.isfile(os.path.join(path, dll))
                   for dll in ("cublas64_12.dll", "cudnn64_9.dll")):
            continue
        for dll in ("cudnn64_9.dll", "cublasLt64_12.dll", "cublas64_12.dll"):
            if dll in loaded:
                continue
            target = os.path.join(path, dll)
            if not os.path.isfile(target):
                continue
            try:
                ctypes.CDLL(target)
                loaded[dll] = target
                PRELOADED.append(target)
            except OSError as e:
                _MISSING.append(f"{target} -> {type(e).__name__}: {e}")
        if "cublas64_12.dll" in loaded and "cudnn64_9.dll" in loaded:
            break


_register()
_preload()


def report():
    """返回人类可读的注册结果，便于体检脚本输出。"""
    lines = []
    for p in REGISTERED:
        has = []
        for dll in ("cublas64_12.dll", "cudnn64_9.dll"):
            if os.path.isfile(os.path.join(p, dll)):
                has.append(dll)
        lines.append(f"  已注册 {p}   [{', '.join(has) if has else '未发现关键 DLL'}]")
    for p in PRELOADED:
        lines.append(f"  已预加载 {p}")
    for m in _MISSING:
        lines.append(f"  注册失败 {m}")
    if not REGISTERED:
        lines.append("  警告: 没有注册任何 DLL 目录，GPU 推理可能失败")
    return "\n".join(lines)


if __name__ == "__main__":
    print("DLL 路径注册结果:")
    print(report())
