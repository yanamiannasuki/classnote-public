#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
PyAV 兼容层。

背景
----
faster-whisper 1.2.1 的 faster_whisper/audio.py 第 46 行：

    with av.open(input_file, mode="r", metadata_errors="ignore") as container:

但 PyAV 19.x 的 av.open 签名是 open(file, mode='r', **kwargs)，只认
format / options / container_options / buffer_size / timeout，不认
metadata_errors，于是抛 TypeError。

metadata_errors 是 FFmpeg 的容器级 AVOption，语义是"遇到坏元数据时忽略"，
对正常录音没有任何影响。这里把它重定向到 PyAV 的 options 字典，从而同时
兼容新旧 PyAV，无需降级或改 site-packages。

用法
----
在任何使用 faster-whisper 的脚本最前面导入：

    import av_compat   # noqa: F401  (必须在 import faster_whisper 之前)

注意：本模块未使用 FFmpeg 私有的 av_log_set_level（那属于 av.logging），
只做参数名重定向。
"""
import av

_original_open = av.open
_PATCHED = False


def _open_compat(*args, **kwargs):
    """把 metadata_errors 从关键字参数挪进 options。"""
    me = kwargs.pop("metadata_errors", None)
    if me is not None:
        opts = dict(kwargs.get("options") or {})
        opts.setdefault("metadata_errors", me)
        kwargs["options"] = opts
    return _original_open(*args, **kwargs)


if not getattr(av.open, "_dsh_patched", False):
    _open_compat._dsh_patched = True
    try:
        _open_compat.__doc__ = _original_open.__doc__
    except Exception:
        pass
    av.open = _open_compat
    _PATCHED = True


def is_patched():
    return _PATCHED
