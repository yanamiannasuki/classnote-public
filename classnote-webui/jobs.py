#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""classnote 后台任务模块 —— 网页端「音频 → 转写 → 清理 → 笔记」的执行器。

用途
----
classnote-webui 的 server.py 目前只能只读浏览已有笔记；本模块补上写入侧：
用户提交一个音频，后台线程依次跑完五步流水线，前端轮询 status() 显示进度。
本文件**不依赖** server.py，可以单独 import、单独测试。

五步流水线
----------
    ① probe       调 src/transcribe.py --probe（--no-vad-check）
                  从输出里读平均音量、时长、采样率；读不到就以"音量未知"继续
    ② prepare     平均音量 < -30 dB 时调 src/preprocess.py --loudnorm 归一化，
                  后续转写改用归一化后的音频；其余情况直接用原音频
    ③ transcribe  调 src/transcribe.py（--vad off，输出 txt/srt/json）
    ④ clean       删掉 Whisper 的固定幻觉句（txt/srt/json 同步删，段数保持一致）
    ⑤ summarize   调 src/summarize.py --course <id>
                  产物 data/<课程 data_dir>/notes/<音频名>_笔记.md

公开接口
--------
    submit(root, audio_path, course_id, language=None) -> str
                                                   提交任务，立刻返回 job_id
    status(job_id) -> dict                         查询单个任务（不存在抛 KeyError）
                                                   返回值含 language / audioInfo
    list_jobs(limit=20) -> list                    最近的任务列表，最新在前
    cancel(job_id) -> bool                         请求取消（已结束返回 False）
    clean_hallucinations(txt, srt, json) -> dict   幻觉清理（供自测/复用）

实现约束
--------
* 只用 Python 标准库（不引入第三方依赖，与项目整体取向一致）。
* 子进程的 stdout/stderr **一律重定向到日志文件**，绝不用管道：
  本项目所在环境对命名管道有限制，capture_output=True / stdout=PIPE
  在长输出时会把进程卡死（classnote 的 pytest.ini 里记着同类踩坑）。
  probe 需要解析子进程输出，做法是子进程照旧写日志，结束后从日志文件的
  字节偏移读回这一段（见 _run_command_capture），同样不碰管道。
* 任务记录放在模块级 dict 里，用 threading.Lock 保护；内存里最多保留 50 个。
* 一个任务一个后台线程（daemon，不阻止解释器退出），不引入线程池/队列。
* probe / prepare 属于"锦上添花"的步骤：失败只记日志、退回原音频，不会让
  整个任务失败；真正会让任务失败的是转写/整理。
"""
import datetime
import shutil
import ctypes
import io
import json
import os
import queue
import re
import stat
import subprocess
import sys
from portable_paths import source_dir
import tempfile
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))

__all__ = [
    "submit",
    "status",
    "list_jobs",
    "cancel",
    "init",
    "queue_depth",
    "JobQueueFull",
    "STATE_INTERRUPTED",
    "clean_hallucinations",
]


# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

# 五步的名字（对应 status()["step"]）；任务结束时 step 置为空字符串
#   0 probe → 1 prepare → 2 transcribe → 3 clean → 4 summarize
STEP_PROBE = "probe"
STEP_PREPARE = "prepare"
STEP_TRANSCRIBE = "transcribe"
STEP_CLEAN = "clean"
STEP_SUMMARIZE = "summarize"
STEP_TOTAL = 5

# 平均音量低于这个值（dB）才做响度归一化。
# 实测教训：-32.8 dB 的录音会让 VAD 把讲课声误判成静音、整段内容被跳过；
# 正常课堂录音在 -21 ~ -22 dB 左右，所以 -30 dB 是一条稳妥的分界。
NORMALIZE_VOLUME_DB = -30.0

# Whisper / faster-whisper 支持的语言代码（与 tokenizer._LANGUAGE_CODES 对齐，共 100 个）。
# submit() 的 language 参数只接受这些代码或 "auto"：像 "中文" 这种值必须同步抛
# ValueError，不能等任务跑到转写步骤才炸（那时用户已经在轮询进度了）。
LANGUAGE_AUTO = "auto"
WHISPER_LANGUAGE_CODES = frozenset((
    "af am ar as az ba be bg bn bo br bs ca cs cy da de el en es et eu fa fi "
    "fo fr gl gu ha haw he hi hr ht hu hy id is it ja jw ka kk km kn ko la "
    "lb ln lo lt lv mg mi mk ml mn mr ms mt my ne nl nn no oc pa pl ps pt ro "
    "ru sa sd si sk sl sn so sq sr su sv sw ta te tg th tk tl tr tt uk ur uz "
    "vi yi yo zh yue"
).split())

# probe 输出的解析正则（见 classnote/src/transcribe.py 的 probe()）：
#   时长   : 1:24:51  (5091.0 秒)      human_time 不到 1 小时时是 m:ss
#   音频流 : codec=aac rate=48000 channels=1
#   平均音量: -28.4 dB   峰值: -3.0 dB
# 时长/采样率都锚定行首：probe 还会打印「语音时长: …」，不锚定会读错。
PROBE_VOLUME_RE = re.compile(r"平均音量\s*[:：]\s*(-?\d+(?:\.\d+)?)\s*dB")
PROBE_DURATION_RE = re.compile(r"^时长\s*[:：]\s*(\d+(?::\d{2}){1,2})", re.MULTILINE)
PROBE_SAMPLE_RATE_RE = re.compile(r"^音频流\s*[:：][^\r\n]*?\brate=(\d+)",
                                  re.MULTILINE)

# 任务状态
STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"

# 已经结束的状态（这些任务不能再取消，也可以被内存淘汰）
TERMINAL_STATES = (STATE_DONE, STATE_FAILED, STATE_CANCELLED)

# 重启后，之前还在 running/queued 的任务会被标成这个状态。
# ★ 绝不能静默重跑：GPU 转写和付费 API 都不便宜，重启自动重跑会烧钱，
#   而且用户可能已经手动处理过了。
STATE_INTERRUPTED = "interrupted"
RETENTION_DAYS = 30

WHISPER_MODEL_CATALOG = (
    {"id": "tiny", "label": "Tiny · 最轻量", "minBytes": 64 * 1024 * 1024,
     "diskEstimate": "约 75 MB", "resource": "低", "quality": "基础"},
    {"id": "base", "label": "Base · 轻量", "minBytes": 128 * 1024 * 1024,
     "diskEstimate": "约 145 MB", "resource": "低", "quality": "基础"},
    {"id": "small", "label": "Small · 均衡", "minBytes": 420 * 1024 * 1024,
     "diskEstimate": "约 480 MB", "resource": "中", "quality": "较好"},
    {"id": "medium", "label": "Medium · 高精度", "minBytes": 1350 * 1024 * 1024,
     "diskEstimate": "约 1.5 GB", "resource": "高", "quality": "高"},
    {"id": "large-v3-turbo", "label": "Large-v3 Turbo · 高精度/较快", "minBytes": 1450 * 1024 * 1024,
     "diskEstimate": "约 1.6 GB", "resource": "高", "quality": "高"},
    {"id": "large-v3", "label": "Large-v3 · 最高精度", "minBytes": 2800 * 1024 * 1024,
     "diskEstimate": "约 3.1 GB", "resource": "很高", "quality": "最高"},
)
_MODEL_REQUIRED_FILES = ("config.json", "model.bin", "tokenizer.json")
_GPU_CACHE = {"checkedAt": 0, "value": {"available": False}}
_GPU_CACHE_LOCK = threading.Lock()

# 内存中最多保留的任务数；超出时优先丢弃最旧的已结束任务
MAX_JOBS = 50

# 排队上限：超过就明确拒绝，而不是无限收活。
# ★ 为什么必须有上限：只有一张 GPU，收进来的任务迟早要排队等；
#   无限收活会让用户以为"提交成功=快好了"，实际要等几小时。
MAX_QUEUED_JOBS = 8

# 任务状态持久化文件名（放在 <项目根>/.cache/webui/ 下，已被 .gitignore 排除）
STATE_FILE_NAME = "jobs-state.json"

# 子进程超时（秒）。给得很宽：
#   · 转写是 GPU 活，2 小时录音实测约 10–20 分钟，但慢机器/长录音可能更久；
#   · 整理要调 DeepSeek API，单次最长 10 分钟，summarize.py 内部还有重试；
#   · 体检（probe）虽然 --no-vad-check，但 transcribe.py 仍会跑 VAD 测量和
#     ffmpeg volumedetect，2 小时录音实测要几分钟（纯 CPU）；
#   · 归一化要完整解码 + 重新编码一遍，耗时与录音时长成正比。
PROBE_TIMEOUT_SEC = 30 * 60
PREPARE_TIMEOUT_SEC = 2 * 60 * 60
TRANSCRIBE_TIMEOUT_SEC = 2 * 60 * 60
SUMMARIZE_TIMEOUT_SEC = 60 * 60

# Whisper 的固定幻觉句（片头片尾常见，整行/整段删除）。
# 与项目既有约定保持一致：simplified 与 traditional 两种写法都覆盖。
HALLUCINATION_RE = re.compile(
    r"请不吝|明镜与点点|明鏡與點點|打赏支持|打賞支持|订阅 转发|訂閱 轉發")


# --------------------------------------------------------------------------
# 模块级任务表（用 _LOCK 保护）
# --------------------------------------------------------------------------
# 结构：job_id -> 任务记录 dict。
# 下划线开头的键是内部字段（路径、时间戳、取消事件等），不进 status() 返回值。
_JOBS = {}
# ★ 用可重入锁（RLock）而不是普通 Lock：
#   为了让"终态先落盘、再可被观察"能在**持锁期间**完成 ——
#   _finish() 持锁时还要调用 _persist()，而 _persist() 自己也要拿这把锁。
_LOCK = threading.RLock()

# --------------------------------------------------------------------------
# 串行队列
# --------------------------------------------------------------------------
# ★ 为什么从"一个任务一个线程"改成"有界队列 + 单个 worker"：
#   只有一个 GPU，多个转写并发只会互相抢显存，反而更慢、还容易 OOM。
#   README 里早就承认"多个任务会争抢单张 GPU"，现在从代码上消灭这个可能。
# ★ 用队列而不是 Semaphore(1)：用信号量时任务会先显示 running 再等许可，
#   用户看到"正在转写"却半小时没动静；队列方案下任务在真正开始前一直是 queued。
_QUEUE = queue.Queue(maxsize=MAX_QUEUED_JOBS)
_WORKER_LOCK = threading.Lock()
_WORKER_STARTED = False

# 状态文件所在的根（第一次用到时确定）
_STATE_ROOT = None
_STATE_LOADED = False


class JobQueueFull(Exception):
    """排队已满，拒绝新任务。

    单独一个异常类型，方便 server.py 返回 429 而不是笼统的 400。
    """


class DiskSpaceLow(Exception):
    """磁盘剩余空间不足以安全处理当前音频。"""


class _JobCancelled(Exception):
    """内部信号：任务被 cancel() 取消（不对外暴露）。"""


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def _now_str():
    """当前本地时间，格式与 status() 里的 startedAt/endedAt 一致。"""
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _expiry_iso(days=None):
    """30 天保留期到期的本地时间（ISO 格式），与 split 出来的 expiresAt 一致。"""
    days = RETENTION_DAYS if days is None else days
    return (datetime.datetime.now()
            + datetime.timedelta(days=days)).isoformat(timespec="seconds")


def _fmt_ts(epoch):
    """epoch 秒 → 本地时间字符串（与 startedAt/endedAt 同格式）；无效值返回空串。"""
    try:
        return datetime.datetime.fromtimestamp(float(epoch)).strftime(
            "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _course_log_path(root, job_id):
    """课程任务专属日志的规范路径：<root>/logs/webui-<id>.log。"""
    return os.path.join(root, "logs", "webui-%s.log" % str(job_id))


def _course_work_dir(root, job_id):
    """课程任务专属临时工作目录：<root>/.cache/audio/webui/<id>。"""
    return os.path.join(root, ".cache", "audio", "webui", str(job_id))


_JOB_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")

# Windows 重解析点里只有 name-surrogate 位（0x20000000）表示"指向另一个路径"
# （symlink / junction / mount point）；OneDrive 云占位符不算链接，见 _is_reparse_point。
_NAME_SURROGATE_BIT = 0x20000000


def _safe_job_id(job_id):
    """任务 id 能否安全拼进路径。

    ★ 用**严格白名单**而不是"黑名单排除"：
      旧写法只拦了 `/ \\ : ..` 和空串，却**放行了空白字符**。
      在 Windows 上 `join(root, ".cache", "standalone", " ")` 的尾随空格会被
      路径 API 剥掉，`realpath` 解析成 `.cache/standalone` 本身；
      状态文件里一条 `id: " "` 的记录就能让清理器 rmtree 掉整个 standalone
      目录（所有独立任务）。正常生成的 id 形如 `job-20261201-190500-ab12`，
      完全落在白名单内。
    """
    return bool(_JOB_ID_PATTERN.fullmatch(str(job_id or "")))


def _is_reparse_point(path):
    """路径本身是否是符号链接 / NTFS Junction（指向另一个路径的重解析点）。

    ★ 为什么不能只用 `os.path.islink()`：Windows 上目录联接（`mklink /J`，
      普通用户即可创建）在 `islink()` 下返回 **False**，但 `realpath()` 会
      跟着它走进去。只查 symlink 挡不住 Junction 把 `.cache/standalone/<id>`
      换成指向 `data/` 或项目外的目录。
    ★ 只认 name-surrogate 位（0x20000000）：OneDrive / 云占位符也带
      FILE_ATTRIBUTE_REPARSE_POINT(0x400) 但不是链接，按 0x400 判会把 OneDrive 里
      的目录误判成 Junction，导致任务目录永远删不掉/孤儿扫描失效（2026-12-22 审查）。
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0) or 0
    return bool(tag & _NAME_SURROGATE_BIT) if tag else False


def _has_reparse_in_path(root, path):
    """`root` 之下到 `path`（含 path）的任何一层是重解析点 → True。

    不检查 root 本身（它是启动参数/项目根，属于信任起点）；只查它下面的
    logs、.cache、.cache/standalone、.cache/audio/webui 这些目录及目标本身。
    path 不在 root 下（`..` 逃逸或跨盘）也返回 True。
    """
    root_abs = os.path.abspath(str(root))
    target = os.path.abspath(str(path))
    try:
        rel = os.path.relpath(target, root_abs)
    except ValueError:
        return True
    if rel == ".." or rel.startswith(".." + os.sep):
        return True
    cur = root_abs
    for part in rel.split(os.sep):
        if part in ("", "."):
            continue
        cur = os.path.join(cur, part)
        if _is_reparse_point(cur):
            return True
    return False


def _course_artifacts_paths(root, job_id):
    """课程任务专属产物的规范路径（从 root + id 重算，不信任状态文件）。"""
    return _course_log_path(root, job_id), _course_work_dir(root, job_id)


def _course_artifacts_ok(root, job_id):
    """课程任务的专属日志/工作目录路径是否安全（id 合法、无重解析点挡路）。"""
    if not _safe_job_id(job_id):
        return False
    log_path, work_dir = _course_artifacts_paths(root, job_id)
    if _has_reparse_in_path(root, log_path):
        return False
    if _has_reparse_in_path(root, work_dir):
        return False
    return True


def _rel_path(root, abs_path):
    """绝对路径 → 相对项目根的路径，并统一用正斜杠（便于前端/日志展示）。"""
    return os.path.relpath(abs_path, root).replace(os.sep, "/")


def _log_has_marker(log_abs, marker):
    """日志文件里是否出现过某个固定标记。

    ★ 用于跨进程传状态：summarize.py 是独立子进程，没法直接改父进程的内存。
      它把结论写进日志（固定字符串），这里再读回来。
      读失败一律返回 False —— 拿不到结论时按"完整"处理，不要误报 partial。
    """
    try:
        with io.open(log_abs, encoding="utf-8", errors="replace") as fh:
            return marker in fh.read()
    except OSError:
        return False


def _append_log(log_abs, message):
    """往任务日志追加一行（带时间戳）。

    日志写失败（例如文件被占用）不应该让任务失败，所以这里吞掉 OSError。
    """
    try:
        with io.open(log_abs, "a", encoding="utf-8") as fh:
            fh.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), message))
    except OSError:
        pass


def _log_tail_hint(log_abs, max_lines=3, max_chars=300):
    """取任务日志的最后几行，用来补充子进程失败的原因。

    ★ 为什么需要：子进程失败时原来只写「返回码 N，详见日志」，
      而前端的 explainTaskError() 靠关键词（ffmpeg / cuda / 401 / 402 /
      429 / winerror 32…）给下一步建议 —— 笼统文案一个关键词都不含，
      于是"错误说明"功能对**最常见的失败类型**实际上永远不会触发。
      把日志尾巴拼进错误信息后，用户直接看到真实原因，前端也能命中规则。

    日志可能很大，只读尾部 8 KiB；读不到就返回空串（不影响主错误）。
    """
    try:
        size = os.path.getsize(log_abs)
        with io.open(log_abs, "rb") as fh:
            fh.seek(max(0, size - 8 * 1024))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    tail = " | ".join(lines[-max_lines:])
    return tail[-max_chars:]


def _command_line(cmd):
    """把命令拼成一行便于复制粘贴的文本（含空格的参数加引号）。"""
    parts = []
    for item in cmd:
        if " " in item:
            parts.append('"%s"' % item)
        else:
            parts.append(item)
    return " ".join(parts)


def _describe_error(exc):
    """把异常转成给人看的错误信息（保留自己的中文说明，其它异常带上类型）。"""
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    if isinstance(exc, (RuntimeError, ValueError)):
        return text
    return "%s: %s" % (type(exc).__name__, text)


# --------------------------------------------------------------------------
# 课程解析（复用 classnote/src/summarize.py 的 parse_courses_yaml）
# --------------------------------------------------------------------------

def _import_summarize(root):
    """按任务给定的项目根导入 summarize 模块。

    为什么复用而不是自己再抄一份 YAML 解析：courses.yaml 的解析在
    summarize.py 里已经处理过引号、行尾注释、行内列表等坑，重复实现容易走样。

    说明：如果同一个进程里先后用过不同的项目根（server.py 的 --root 可以换），
    sys.modules 里可能缓存着另一个路径的 summarize，这里按 __file__ 校验，
    对不上就卸载后重新导入。
    """
    src_dir = source_dir(root)
    summarize_py = os.path.join(src_dir, "summarize.py")
    if not os.path.isfile(summarize_py):
        raise ValueError("项目根下没有 src/summarize.py：%s" % root)
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    module = sys.modules.get("summarize")
    if module is not None:
        loaded = os.path.abspath(getattr(module, "__file__", "") or "")
        if loaded != os.path.abspath(summarize_py):
            del sys.modules["summarize"]
            module = None
    if module is None:
        import summarize as module       # noqa: F401  （按上面的 sys.path 定位）
    return module


def _course_info(root, course_id):
    """在 courses.yaml 里按 id 找课程，返回 {id, dataDir, name, language}。

    找不到就抛 ValueError（调用方 submit 会原样抛给前端）。
    """
    summarize_mod = _import_summarize(root)
    courses_path = os.path.join(root, "courses.yaml")
    _defaults, courses = summarize_mod.parse_courses_yaml(courses_path)

    course = None
    for item in courses:
        if item.get("id") == course_id:
            course = item
            break
    if course is None:
        raise ValueError(
            "courses.yaml 里没有 id=%s 的课程（共注册 %d 门）"
            % (course_id, len(courses)))

    # data_dir 是中文目录名；未填写时退回 id
    data_dir = course.get("data_dir") or course.get("id") or course_id
    name = course.get("name") or data_dir
    # language: zh（默认）或 auto（中英混排的课必须 auto，否则英文段会被硬解成中文幻觉）
    language = course.get("language") or _defaults.get("language") or "zh"
    return {"id": course_id, "dataDir": data_dir, "name": name,
            "language": language}


def _configured_whisper_model(root):
    """读取与 transcribe.py 相同的项目 defaults.whisper_model。"""
    try:
        _defaults, _courses = _import_summarize(root).parse_courses_yaml(
            os.path.join(root, "courses.yaml"))
        return (_defaults.get("whisper_model") or "large-v3").strip()
    except Exception:
        return "large-v3"


def _configured_whisper_device(root):
    try:
        defaults, _courses = _import_summarize(root).parse_courses_yaml(
            os.path.join(root, "courses.yaml"))
        return (defaults.get("device") or "cuda").strip().lower()
    except Exception:
        return "cuda"


# CUDA 专用精度：CPU 上 CTranslate2 会直接抛 ValueError，必须回退 int8
_CUDA_ONLY_COMPUTE = frozenset(("float16", "int8_float16", "bfloat16"))


def _configured_compute_type(root):
    try:
        defaults, _courses = _import_summarize(root).parse_courses_yaml(
            os.path.join(root, "courses.yaml"))
        return (defaults.get("compute_type") or "int8_float16").strip().lower()
    except Exception:
        return "int8_float16"


def _effective_compute_type(root, device):
    """按设备返回安全的 transcribe.py --compute 精度。"""
    compute = _configured_compute_type(root)
    if device == "cpu" and compute in _CUDA_ONLY_COMPUTE:
        return "int8"
    return compute


_CUDA_REQUIRED_DLLS = ("cublas64_12.dll", "cudnn64_9.dll")


def _cuda_dll_candidates():
    """复用 classnote/src/dll_paths.py 的候选目录推导，但不 import torch。"""
    dirs = []
    for prefix in dict.fromkeys((sys.prefix, getattr(sys, "base_prefix", None) or sys.prefix)):
        dirs.append(os.path.join(prefix, "Lib", "site-packages", "torch", "lib"))
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        py_progs = os.path.join(local_appdata, "Programs", "Python")
        if os.path.isdir(py_progs):
            for name in sorted(os.listdir(py_progs), reverse=True):
                if name.lower().startswith("python"):
                    dirs.append(os.path.join(
                        py_progs, name, "Lib", "site-packages", "torch", "lib"))
    for key in ("TORCH_LIB", "CLASSNOTE_CUDA_LIB_DIR"):
        value = os.environ.get(key)
        if value:
            dirs.append(value)
    try:
        import importlib.util
        for pkg in ("nvidia.cublas", "nvidia.cudnn"):
            spec = importlib.util.find_spec(pkg)
            if spec and spec.submodule_search_locations:
                for loc in spec.submodule_search_locations:
                    dirs.append(os.path.join(loc, "bin"))
    except (ImportError, ValueError):
        pass
    return [d for d in dict.fromkeys(dirs) if d]


def _has_cuda_runtime():
    """检查 cuBLAS 12 + cuDNN 9 DLL 是否可见；不 import torch、不初始化 GPU。"""
    found = set()
    for directory in _cuda_dll_candidates():
        for dll in _CUDA_REQUIRED_DLLS:
            if os.path.isfile(os.path.join(directory, dll)):
                found.add(dll)
        if len(found) == len(_CUDA_REQUIRED_DLLS):
            return True
    return False


def _portable_cpu_variant():
    """显式 CLASSNOTE_PORTABLE_VARIANT=cpu 或传统 CPU 便携包均禁用 GPU。"""
    variant = (os.environ.get("CLASSNOTE_PORTABLE_VARIANT") or "").strip().lower()
    if variant == "gpu":
        return False
    if variant == "cpu":
        return True
    return bool(os.environ.get("CLASSNOTE_CODE_ROOT"))


def _device_unavailable_reason(device):
    """返回设备不可用的中文原因；可用时返回空串。"""
    if device != "cuda":
        return ""
    if _portable_cpu_variant():
        return "当前为 CPU 便携包，不含 CUDA/cuDNN 组件，无法使用 GPU 转写"
    if not _gpu_info().get("available"):
        return "未检测到可用 NVIDIA GPU，无法使用 CUDA 转写"
    if not _has_cuda_runtime():
        return "未检测到 CUDA/cuDNN 运行库（cublas64_12.dll / cudnn64_9.dll），无法使用 CUDA 转写"
    return ""


def validate_device_choice(root, device):
    """校验并规范化设备选择，返回 (device, compute_type)。"""
    value = str(device or "").strip().lower()
    if value not in ("cpu", "cuda"):
        raise ValueError("转写设备只支持 cpu 或 cuda")
    reason = _device_unavailable_reason(value)
    if reason:
        raise ValueError(reason)
    return value, _effective_compute_type(root, value)


def _model_path(root, model_id):
    value = str(model_id or _configured_whisper_model(root)).strip()
    if os.path.isabs(value):
        return value
    if "/" in value or "\\" in value:
        return os.path.abspath(os.path.join(root, value))
    return os.path.join(root, "models", "faster-whisper-" + value)


def _model_complete(path, model_id=None):
    try:
        if not all(os.path.isfile(os.path.join(path, name))
                   for name in _MODEL_REQUIRED_FILES):
            return False
        if model_id in ("large-v3", "large-v3-turbo") and not os.path.isfile(
                os.path.join(path, "preprocessor_config.json")):
            return False
        if not any(os.path.isfile(os.path.join(path, name))
                   for name in ("vocabulary.json", "vocabulary.txt")):
            return False
        spec = next((x for x in WHISPER_MODEL_CATALOG
                     if x["id"] == model_id), None)
        size = os.path.getsize(os.path.join(path, "model.bin"))
        return bool(size and (not spec or size >= spec["minBytes"]))
    except OSError:
        return False


def _system_memory_bytes():
    if os.name != "nt":
        return None
    class _MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    status = _MemoryStatus()
    status.dwLength = ctypes.sizeof(status)
    try:
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullTotalPhys)
    except (AttributeError, OSError):
        pass
    return None


def _gpu_info():
    now = time.time()
    with _GPU_CACHE_LOCK:
        if now - _GPU_CACHE["checkedAt"] < 60:
            return dict(_GPU_CACHE["value"])
        result = {"available": False}
        if os.name == "nt":
            try:
                with tempfile.TemporaryFile(mode="w+b") as output:
                    proc = subprocess.run(
                        ["nvidia-smi", "--query-gpu=name,memory.total,memory.free",
                         "--format=csv,noheader,nounits"],
                        stdout=output, stderr=subprocess.DEVNULL,
                        timeout=3, check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    if proc.returncode == 0:
                        output.seek(0)
                        line = output.readline().decode("utf-8", "replace").strip()
                        parts = [p.strip() for p in line.split(",")]
                        if len(parts) >= 3:
                            result = {"available": True, "name": parts[0],
                                      "memoryTotalBytes": int(parts[1]) * 1024 * 1024,
                                      "memoryFreeBytes": int(parts[2]) * 1024 * 1024}
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
        _GPU_CACHE["checkedAt"] = now
        _GPU_CACHE["value"] = result
        return dict(result)


def _recommend_model(ram_bytes, gpu, configured_device="cuda"):
    gib = 1024 ** 3
    if configured_device != "cpu" and gpu.get("available"):
        vram = gpu.get("memoryFreeBytes", 0)
        if vram >= 8 * gib:
            return "large-v3", "检测到 NVIDIA 显卡，当前可用显存不少于 8 GB。"
        if vram >= 5 * gib:
            return "large-v3-turbo", "检测到 NVIDIA 显卡，可用显存适合 Turbo 模型。"
        if vram >= 2 * gib:
            return "small", "显存有限，建议用 Small 降低显存占用。"
        return "base", "显卡可用显存较少，建议选 Base。"
    prefix = ("项目配置使用 CPU；" if configured_device == "cpu"
              else "未检测到可用 NVIDIA 显卡，且项目仍配置为 CUDA；改为 CPU 后可采用以下建议：")
    if ram_bytes is not None and ram_bytes >= 24 * gib:
        return "medium", prefix + "系统内存充足，可考虑 CPU Medium。"
    if ram_bytes is not None and ram_bytes >= 12 * gib:
        return "small", prefix + "CPU 模式建议从 Small 起步。"
    if ram_bytes is not None and ram_bytes >= 6 * gib:
        return "base", prefix + "Base 对 CPU 和内存较友好。"
    return "tiny", prefix + "内存较少或不可读，Tiny 是较稳妥的 CPU 起点。"


def runtime_status(root):
    """汇总本机模型、硬件推荐和当前项目盘剩余空间。"""
    root = os.path.abspath(str(root))
    default_model = _configured_whisper_model(root)
    configured_device = _configured_whisper_device(root)
    models = []
    for spec in WHISPER_MODEL_CATALOG:
        entry = dict(spec)
        entry["downloaded"] = _model_complete(
            _model_path(root, spec["id"]), spec["id"])
        models.append(entry)
    default_spec = next((x for x in WHISPER_MODEL_CATALOG
                         if x["id"] == default_model), None)
    default_downloaded = _model_complete(
        _model_path(root, default_model), default_spec["id"] if default_spec else None)
    ram = _system_memory_bytes()
    portable = bool(os.environ.get("CLASSNOTE_CODE_ROOT"))
    gpu = {"available": False} if _portable_cpu_variant() else _gpu_info()
    if portable:
        gib = 1024 ** 3
        recommended = "small" if ram and ram >= 12 * gib else "base" if ram and ram >= 6 * gib else "tiny"
        reason = "CPU INT8 便携版根据内存推荐，模型越大通常转写越慢。"
    else:
        recommended, reason = _recommend_model(ram, gpu, configured_device)
    try:
        disk_free = shutil.disk_usage(root).free
    except OSError:
        disk_free = None
    return {
        "portable": portable,
        "models": models,
        "defaultModel": default_model,
        "defaultModelDownloaded": default_downloaded,
        "configuredDevice": configured_device,
        "computeType": _effective_compute_type(root, configured_device),
        "gpuAvailable": bool(gpu.get("available")),
        "cudaRuntimeAvailable": _has_cuda_runtime(),
        "gpuUnavailableReason": _device_unavailable_reason("cuda"),
        "recommendedModel": recommended,
        "recommendationReason": reason,
        "systemMemoryBytes": ram,
        "cpuLogicalCount": os.cpu_count(),
        "gpu": gpu,
        "diskFreeBytes": disk_free,
        "diskLow": disk_free is not None and disk_free < 8 * 1024 ** 3,
    }


def _validate_task_model(root, model):
    configured = _configured_whisper_model(root)
    selected = str(model or configured).strip()
    if not selected:
        selected = "large-v3"
    if model and selected not in {item["id"] for item in WHISPER_MODEL_CATALOG}:
        raise ValueError("所选 Whisper 模型不在支持列表中")
    spec = next((x for x in WHISPER_MODEL_CATALOG if x["id"] == selected), None)
    if not _model_complete(_model_path(root, selected), selected if spec else None):
        raise ValueError("Whisper 模型 %s 尚未完整下载。请先运行 .venv/Scripts/python.exe src/download_model.py --model %s"
                         % (selected, selected if spec else "<模型名>"))
    return selected


def _recheck_model_available(root, model):
    """在持有任务锁时再次检查模型，避免与界面删除模型交错。"""
    catalog = {item["id"] for item in WHISPER_MODEL_CATALOG}
    if not _model_complete(_model_path(root, model), model if model in catalog else None):
        raise ValueError("模型已不可用，请先下载模型")


def _check_disk_space(root, audio_path):
    try:
        free = shutil.disk_usage(root).free
        audio_bytes = os.path.getsize(audio_path)
    except OSError as exc:
        raise DiskSpaceLow("无法检查项目磁盘空间：%s" % exc) from None
    required = max(512 * 1024 * 1024, audio_bytes * 2 + 256 * 1024 * 1024)
    if free < required:
        raise DiskSpaceLow("磁盘空间不足：当前可用 %.1f GB，建议至少保留 %.1f GB 后再处理。"
                           % (free / (1024 ** 3), required / (1024 ** 3)))


def _normalize_language(language, fallback):
    """校验并归一化 submit() 的 language 参数。

    None / 空白串 → 沿用课程配置（fallback）；"auto" 或 Whisper 语言代码
    （zh、en、ja …）→ 覆盖课程配置；其它值（如 "中文"）抛 ValueError。
    大小写和首尾空白会被归一化掉，最终值原样传给 transcribe.py 的 --language。

    为什么在这里同步抛错：language 是传给子进程的参数，若非法值一路传到
    transcribe.py 才报错，任务已经进入 running，前端只能看到含糊的失败；
    参数错误就该在 submit() 阶段立刻告诉用户。
    """
    if language is None:
        return fallback
    if not isinstance(language, str):
        raise ValueError(
            "language 必须是字符串（None / 空串表示沿用课程配置）：%r"
            % (language,))
    value = language.strip().lower()
    if not value:
        return fallback
    if value != LANGUAGE_AUTO and value not in WHISPER_LANGUAGE_CODES:
        raise ValueError(
            "language 参数不合法：%r（可选 auto 或 Whisper 语言代码，如 zh、en；"
            "None / 空串表示沿用课程配置）" % (language,))
    return value


# --------------------------------------------------------------------------
# Whisper 幻觉清理
# --------------------------------------------------------------------------

def _clean_txt_file(path):
    """删掉 .txt 里匹配幻觉正则的整行，原地重写。返回 (删除行数, 剩余行数)。"""
    with io.open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()

    kept = [line for line in lines if not HALLUCINATION_RE.search(line)]
    removed = len(lines) - len(kept)
    if removed:
        # 与 transcribe.py 的写法保持一致：每段一行，行尾一个 \n
        with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(kept) + ("\n" if kept else ""))
    return removed, len(kept)


def _clean_json_file(path):
    """删掉 .json 里 text 匹配幻觉正则的 segment，原地重写。

    返回 (删除段数, 剩余段数)。.json 是三个格式里的"权威段数"来源。
    """
    with io.open(path, encoding="utf-8") as fh:
        data = json.load(fh)

    segments = data.get("segments")
    if not isinstance(segments, list):
        raise ValueError("转写 .json 缺少 segments 列表：%s" % path)

    kept = []
    for segment in segments:
        text = segment.get("text") or ""
        if HALLUCINATION_RE.search(text):
            continue
        kept.append(segment)

    removed = len(segments) - len(kept)
    if removed:
        data["segments"] = kept
        with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    return removed, len(kept)


def _split_srt_blocks(text):
    """把 SRT 文本按空行切成块（保留块内的原始行，不做解析）。

    不用 re.split(r"\\n\\s*\\n") 是为了避免把"空白行属于分隔符"这件事
    写死在正则里 —— 逐行扫描对 Windows 换行、连续空行都更稳。
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks = []
    current = []
    for line in text.split("\n"):
        if line.strip() == "":
            if current:
                blocks.append("\n".join(current))
                current = []
        else:
            current.append(line)
    if current:
        blocks.append("\n".join(current))
    return blocks


def _renumber_srt_block(block, index):
    """把一整个 SRT 块重编号为 index；时间轴与文本原样保留。"""
    lines = block.split("\n")
    ts_index = None
    for i, line in enumerate(lines):
        if "-->" in line:
            ts_index = i
            break
    if ts_index is None:
        # 不是标准块（没有时间轴）：原样保留，只补一个序号
        return "%d\n%s" % (index, block)
    new_lines = [str(index), lines[ts_index].strip()]
    new_lines.extend(lines[ts_index + 1:])
    return "\n".join(new_lines)


def _clean_srt_file(path):
    """删掉 .srt 里匹配幻觉正则的整块，然后从头重新编号。

    返回 (删除块数, 剩余块数)。
    """
    with io.open(path, encoding="utf-8") as fh:
        raw = fh.read()

    blocks = _split_srt_blocks(raw)
    kept = []
    removed = 0
    for block in blocks:
        # 时间轴里不会有中文，所以直接对整块匹配即可
        if HALLUCINATION_RE.search(block):
            removed += 1
            continue
        kept.append(_renumber_srt_block(block, len(kept) + 1))

    if removed:
        # 与 transcribe.py 一致：每块后面跟一个空行
        body = "".join(block + "\n\n" for block in kept)
        with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
    return removed, len(kept)


def clean_hallucinations(txt_path, srt_path=None, json_path=None):
    """同步清理 txt / srt / json 三种转写产物里的 Whisper 固定幻觉句。

    参数
    ----
    txt_path  : 转写稿 .txt 路径（必填）
    srt_path  : 字幕 .srt 路径；为 None 或文件不存在时跳过
    json_path : 带时间戳的 .json 路径；为 None 或文件不存在时跳过

    返回
    ----
    dict：
        txtRemoved / srtRemoved / jsonRemoved  三个文件各自删掉了多少
        txtSegments / srtSegments / jsonSegments  清理后各自还剩多少
        （被跳过的格式对应值为 None）

    约定
    ----
    三个文件由同一批 Whisper segment 生成，删除规则一一对应，
    所以清理后三者的「段数」必须相等（项目既有约定，tests/test_timestamps.py
    里有 test_three_formats_consistent 校验）。
    """
    result = {
        "txtRemoved": 0, "srtRemoved": 0, "jsonRemoved": 0,
        "txtSegments": None, "srtSegments": None, "jsonSegments": None,
    }

    if txt_path and os.path.isfile(txt_path):
        removed, kept = _clean_txt_file(txt_path)
        result["txtRemoved"], result["txtSegments"] = removed, kept

    if srt_path and os.path.isfile(srt_path):
        removed, kept = _clean_srt_file(srt_path)
        result["srtRemoved"], result["srtSegments"] = removed, kept

    if json_path and os.path.isfile(json_path):
        removed, kept = _clean_json_file(json_path)
        result["jsonRemoved"], result["jsonSegments"] = removed, kept

    return result


# --------------------------------------------------------------------------
# 子进程执行（日志文件重定向 + 取消 + 超时）
# --------------------------------------------------------------------------

def _python_exe(root):
    """挑子进程用的 Python：优先项目自己的 .venv（transcribe 需要 CUDA 依赖）。"""
    if os.environ.get("CLASSNOTE_CODE_ROOT"):
        return sys.executable
    venv_python = os.path.join(root, ".venv", "Scripts", "python.exe")
    if os.path.isfile(venv_python):
        return venv_python
    if sys.executable:
        return sys.executable
    raise RuntimeError("找不到可用的 Python 解释器")


def _terminate(proc):
    """结束子进程：先 terminate，10 秒不退再 kill，最后尽量把句柄收干净。"""
    try:
        if proc.poll() is None:
            proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _wait_process(record, proc, timeout_sec, label):
    """等待子进程结束，同时响应「取消」与「超时」。

    返回子进程返回码。被取消时先终止进程再抛 _JobCancelled；
    超时先终止进程再抛 RuntimeError。
    """
    deadline = time.time() + timeout_sec
    while True:
        try:
            return proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        if record["_cancel"].is_set():
            _append_log(record["_logAbs"],
                        "收到取消，终止子进程（pid=%s）" % proc.pid)
            _terminate(proc)
            raise _JobCancelled()
        if time.time() > deadline:
            _append_log(record["_logAbs"],
                        "子进程超时 %d 秒，终止（pid=%s）" % (timeout_sec, proc.pid))
            _terminate(proc)
            raise RuntimeError("%s超时（超过 %d 秒），已终止子进程"
                               % (label, timeout_sec))


def _child_env(root=None, include_api_key=False):
    """流水线子进程的环境变量。

    转写/整理脚本会打印 ✅⚠️ 这类 emoji，按系统默认编码（cp936/GBK）写日志会
    UnicodeEncodeError；强制子进程用 UTF-8，和日志文件的编码保持一致。
    PYTHONUNBUFFERED 关掉输出缓冲，日志实时落盘：前端/用户能及时看到进度。
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    if root and include_api_key:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import secrets_store
        api_key = secrets_store.load_api_key()
        if api_key:
            env["CLASSNOTE_UI_API_KEY"] = api_key
    return env


def _run_command(record, cmd, timeout_sec, label):
    """执行一个流水线子进程，stdout/stderr 直接追加到任务日志文件。

    ★ 一定要用文件重定向，不能用管道（PIPE）：
      本项目环境对命名管道有限制，长输出时管道会卡住，子进程永远不结束。
    """
    log_abs = record["_logAbs"]
    _append_log(log_abs, "")
    _append_log(log_abs, "$ " + _command_line(cmd))

    env = _child_env(record.get("_root"), include_api_key=(label == "整理"))

    with io.open(log_abs, "ab") as log_handle:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=record["_root"],
                stdin=subprocess.DEVNULL,      # 不让子进程等 stdin（不是管道）
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                env=env,
            )
        except OSError as exc:
            raise RuntimeError("启动子进程失败：%s（命令：%s）"
                               % (exc, _command_line(cmd)))

        with _LOCK:
            record["_proc"] = proc
        try:
            returncode = _wait_process(record, proc, timeout_sec, label)
        finally:
            with _LOCK:
                record["_proc"] = None

    _append_log(log_abs, "返回码 %d" % returncode)
    return returncode


def _run_command_capture(record, cmd, timeout_sec, label):
    """执行子进程，并把**这一次**写进任务日志的那段文本读回来。

    约束不变：子进程输出仍然是文件重定向（追加到任务日志），不碰管道。
    做法是先记下日志文件当前字节长度，子进程结束后从该偏移读回新增内容 ——
    这样既能拿到真实 stdout 去解析，又不用额外建临时文件。日志里都是整行
    追加，偏移一定落在行边界上；万一读取失败就返回空串，不影响主流程。
    """
    log_abs = record["_logAbs"]
    try:
        offset = os.path.getsize(log_abs)
    except OSError:
        offset = 0

    returncode = _run_command(record, cmd, timeout_sec, label)

    try:
        with io.open(log_abs, "rb") as fh:
            fh.seek(offset)
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        text = ""
    return returncode, text


# --------------------------------------------------------------------------
# 音频体检（probe）与音量归一化（prepare）
# --------------------------------------------------------------------------

def _parse_probe_output(text):
    """从 transcribe.py --probe 的输出里解析平均音量 / 时长 / 采样率。

    返回 {"volumeDb": float|None, "duration": str, "sampleRate": str}：
    解析不出来就留 None / 空串，由调用方按"未知"处理（probe 失败不致命）。
    """
    info = {"volumeDb": None, "duration": "", "sampleRate": ""}
    if not text:
        return info

    match = PROBE_VOLUME_RE.search(text)
    if match:
        try:
            info["volumeDb"] = float(match.group(1))
        except ValueError:                     # 理论上不会发生，防御一下
            pass

    match = PROBE_DURATION_RE.search(text)
    if match:
        info["duration"] = match.group(1)

    match = PROBE_SAMPLE_RATE_RE.search(text)
    if match:
        info["sampleRate"] = match.group(1)

    return info


def _should_normalize(volume_db):
    """按平均音量判断要不要做响度归一化。

    音量未知（None）不归一化：宁可原样转写，也不要在没有依据时多编一遍音频。
    """
    return volume_db is not None and volume_db < NORMALIZE_VOLUME_DB


def _update_record(record, **fields):
    """在 _LOCK 下更新任务记录的若干字段（status() 会并发读它）。"""
    with _LOCK:
        current = _JOBS.get(record["id"])
        if current is None:
            return
        current.update(fields)


def _probe_audio(record, python_exe, src_dir):
    """第 0 步：调 transcribe.py --probe 量出平均音量/时长/采样率。

    ★ 体检失败一律不中断任务（解析失败、子进程报错、超时都算）：
      音量置为 None，日志写"音量未知"，后面 prepare 会直接跳过归一化。
    ★ 用 --no-vad-check 跳过 VAD 一致性检查（那一步要多花十几秒）；
      但 transcribe.py 的 probe() 仍会跑 VAD 测量和 ffmpeg volumedetect，
      所以这是一个纯 CPU、可能要几分钟的步骤，超时给到 30 分钟。
    """
    log_abs = record["_logAbs"]
    audio_path = record["_audioPath"]
    probe_cmd = [
        python_exe,
        os.path.join(src_dir, "transcribe.py"),
        "--probe", audio_path,
        "--no-vad-check",
    ]

    info = {"volumeDb": None, "duration": "", "sampleRate": ""}
    try:
        returncode, output = _run_command_capture(
            record, probe_cmd, PROBE_TIMEOUT_SEC, "音频体检")
    except _JobCancelled:
        raise
    except Exception as exc:                   # noqa: BLE001
        _append_log(log_abs, "⚠️ 音频体检失败（%s），音量未知，继续后续步骤"
                    % _describe_error(exc))
        return info

    if returncode != 0:
        _append_log(log_abs, "⚠️ 体检进程返回码 %d，尝试从已有输出里解析"
                    % returncode)
    info = _parse_probe_output(output)
    _update_record(record,
                   _volumeDb=info["volumeDb"],
                   _duration=info["duration"],
                   _sampleRate=info["sampleRate"])

    if info["volumeDb"] is None:
        _append_log(log_abs, "音频体检：音量未知（输出里没有平均音量信息）")
    else:
        _append_log(
            log_abs,
            "音频体检：平均音量 %.1f dB / 时长 %s / 采样率 %s"
            % (info["volumeDb"], info["duration"] or "未知",
               info["sampleRate"] or "未知"))
    return info


def _prepare_audio(record, python_exe, src_dir):
    """第 1 步：音量偏低时用 preprocess.py --loudnorm 归一化。

    返回转写要用的音频路径（归一化成功是新文件，其余情况是原文件），
    同时把结果写进 record["_workAudioPath"] / record["_normalized"]。
    归一化失败不中断任务：记日志、退回原音频继续转写。
    """
    log_abs = record["_logAbs"]
    root = record["_root"]
    source = record["_audioPath"]
    volume_db = record.get("_volumeDb")
    if not _should_normalize(volume_db):
        return source

    work_dir = record["_workDir"]
    # ★ 归一化文件**保留原文件名**（只换目录），不能加 "_norm" 后缀：
    #   transcribe.py 用「输入文件的 stem」给产物命名，一旦变成 xxx_norm.txt，
    #   就和 record 里预期的 xxx.txt 对不上，转写会报"缺少产物"。
    base_name = os.path.basename(source)
    stem = os.path.splitext(base_name)[0]
    norm_path = os.path.join(work_dir, base_name)

    try:
        os.makedirs(work_dir, exist_ok=True)
    except OSError as exc:
        _append_log(log_abs, "⚠️ 归一化目录创建失败（%s），跳过归一化，用原音频"
                    % _describe_error(exc))
        return source

    _append_log(log_abs, "音量偏低（%.1f dB < %.0f dB），开始响度归一化…"
                % (volume_db, NORMALIZE_VOLUME_DB))
    prepare_cmd = [
        python_exe,
        os.path.join(src_dir, "preprocess.py"),
        source,
        "--loudnorm",
        "--out", norm_path,
    ]
    try:
        returncode = _run_command(record, prepare_cmd,
                                  PREPARE_TIMEOUT_SEC, "音量归一化")
    except _JobCancelled:
        raise
    except Exception as exc:                   # noqa: BLE001
        _append_log(log_abs, "⚠️ 归一化失败（%s），改用原音频继续转写"
                    % _describe_error(exc))
        return source

    if returncode != 0 or not os.path.isfile(norm_path):
        _append_log(log_abs,
                    "⚠️ 归一化失败（返回码 %d，输出文件%s），改用原音频继续转写"
                    % (returncode,
                       "存在" if os.path.isfile(norm_path) else "缺失"))
        return source

    _update_record(record, _normalized=True, _workAudioPath=norm_path)
    _append_log(log_abs, "✅ 已归一化音量（%.1f dB → loudnorm I=-16 LUFS），"
                "转写改用 %s" % (volume_db, _rel_path(root, norm_path)))
    return norm_path


# --------------------------------------------------------------------------
# 任务记录与状态快照
# --------------------------------------------------------------------------

def _snapshot(record):
    """把内部记录整理成 status() 规定的公开字典。

    每次调用都新建 dict（audioInfo 也是新 dict），调用方修改它不会影响内部状态。
    键数固定 17 个：id/state/step/stepIndex/stepTotal/message/audio/courseId/
    courseName/elapsedSec/logFile/outputs/error/startedAt/endedAt（原有 15 个，
    前端已在用），加 language 与 audioInfo。
    """
    state = record["state"]
    if record["_ended"] is not None:
        elapsed = record["_ended"] - record["_created"]
    elif state == STATE_QUEUED:
        elapsed = 0.0
    else:
        elapsed = time.time() - record["_created"]
    return {
        "id": record["id"],
        "state": state,
        "step": record["step"],
        "stepIndex": record["stepIndex"],
        "stepTotal": STEP_TOTAL,
        "message": record["message"],
        "audio": record["audio"],
        "courseId": record["courseId"],
        "courseName": record["courseName"],
        "elapsedSec": round(max(0.0, elapsed), 1),
        "logFile": record["logFile"],
        "outputs": dict(record["outputs"]),
        "error": record["error"],
        "startedAt": record["startedAt"],
        "endedAt": record["endedAt"],
        # 本次实际使用的语言（网页覆盖 > 课程配置）
        "language": record.get("_language") or "",
        # 笔记是否被截断（finish_reason=length）—— 前端据此显示"部分完成"
        "partial": bool(record.get("_partial")),
        # 取消请求是否已受理（不代表进程已停）：
        #   排队中的任务被取消后要等 worker 出队时才会变成 cancelled，
        #   这期间也应显示"取消中…"（否则按钮一直可点、像没生效）。
        "cancelRequested": bool(record.get("_cancel")
                                and record["_cancel"].is_set()
                                and record["state"] in (STATE_QUEUED, STATE_RUNNING)),
        # 音频体检结果；probe 还没跑完时 volumeDb=None、其余为空
        "audioInfo": {
            "volumeDb": record.get("_volumeDb"),
            "duration": record.get("_duration") or "",
            "sampleRate": record.get("_sampleRate") or "",
            "normalized": bool(record.get("_normalized")),
        },
        # 模块 6：任务列表要显示创建时间与最近更新时间（本地时间字符串）
        "createdAt": _fmt_ts(record.get("_created")),
        "updatedAt": _fmt_ts(record.get("_updated") or record.get("_ended")
                             or record.get("_started") or record.get("_created")),
        "kind": record.get("_kind", "course"),
        "aiSummary": bool(record.get("_aiSummary")),
        "expiresAt": record.get("_expiresAt") or "",
        "downloads": {"audio": record.get("_audioRel") or ""},
        "model": record.get("_model") or "",
    }


def _check_cancel(record):
    """步骤开始前检查取消标志；已请求取消就抛内部异常。"""
    if record["_cancel"].is_set():
        raise _JobCancelled()


def _set_step(record, step, step_index, message):
    """更新「当前第几步」并写一条日志。"""
    with _LOCK:
        current = _JOBS.get(record["id"])
        if current is None:
            return
        current["step"] = step
        current["stepIndex"] = step_index
        current["message"] = message
        current["_updated"] = time.time()
    _append_log(record["_logAbs"],
                "---- 第 %d/%d 步：%s ----"
                % (step_index + 1, STEP_TOTAL, message))


def _finish(job_id, state, message, error=""):
    """把任务置为终态，写入结束时间，补一条结束日志，并把状态落盘。

    ★ 为什么整段都在 `with _LOCK:` 里（包括落盘）
    ------------------------------------------------------------------
    曾经的写法是：锁里改 state → 释放锁 → 再 `_persist()`。
    这留下一个窗口：`status()` 已经能看到 `done`，但**状态文件里还是
    `running`**。用户看到"完成"后立刻重启服务，恢复时就会把这条任务
    误判成 `interrupted`（"已中断"）。

    实测后果：`test_restart_keeps_history` 在磁盘较慢的机器上**稳定失败**，
    磁盘快的机器上碰巧能过 —— 典型的时序 bug，靠运气才绿。

    现在落盘发生在持锁期间，而 `status()`/`list_jobs()` 也要拿这把锁，
    所以「观察者看到 done」必然发生在「done 已经写进文件」之后。
    代价是终态转换时多占用锁几毫秒（一次文件替换），完全值得。
    """
    with _LOCK:
        record = _JOBS.get(job_id)
        if record is None:
            return
        record["state"] = state
        record["step"] = ""
        record["message"] = message
        record["error"] = error
        record["endedAt"] = _now_str()
        record["_ended"] = time.time()
        record["_updated"] = time.time()
        record["_proc"] = None
        if state == STATE_DONE:
            record["stepIndex"] = STEP_TOTAL     # 五步都完成了
        log_abs = record["_logAbs"]
        elapsed = record["_ended"] - record["_created"]

        if state == STATE_DONE:
            _append_log(log_abs, "✅ 任务完成，总用时 %.1f 秒" % elapsed)
        else:
            suffix = ("，错误：" + error) if error else ""
            _append_log(log_abs, "任务结束：%s%s" % (state, suffix))

        # ★ 必须在持锁期间落盘（_LOCK 是 RLock，这里再拿一次没问题）。
        #   释放锁之前就写完文件，观察者才不会看到"内存 done / 文件 running"。
        _persist()


# --------------------------------------------------------------------------
# 状态持久化
# --------------------------------------------------------------------------
# ★ 为什么要落盘：服务重启后内存任务表就空了，用户之前跑的任务查不到，
#   日志文件名也对不上，很困惑。落盘之后历史仍可查。
# ★ 为什么重启**不自动重跑**：GPU 转写和付费 API 都不便宜，
#   自动重跑等于替用户花钱；而且用户可能已经手动处理过。

# 只持久化"展示用"的字段：不存绝对路径以外的隐私内容，也绝不含 Key/token。
_PERSIST_FIELDS = (
    "id", "state", "step", "stepIndex", "message", "audio", "courseId",
    "courseName", "logFile", "outputs", "error", "startedAt", "endedAt",
    "_language", "_volumeDb", "_duration", "_sampleRate", "_normalized",
    "_partial", "_created", "_started", "_ended",
    "_kind", "_aiSummary", "_expiresAt", "_taskDir", "_audioRel",
    "_model", "_updated", "_audioPath",
)


def _state_path(root):
    return os.path.join(root, ".cache", "webui", STATE_FILE_NAME)


def _atomic_write_json(path, payload):
    """临时文件 + fsync + os.replace。半截 JSON 比没有更糟。"""
    folder = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".jobs-", suffix=".tmp", dir=folder)
    fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
    try:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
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


def _persist():
    """把任务表的关键字段写入状态文件。失败不影响任务本身。

    ★ 取快照与写文件必须在**同一把锁**内完成（2026-12-22 审查修复）：
      旧写法在 `with _LOCK:` 里取完快照就释放，再到锁外 `_atomic_write_json`。
      并发下可能出现：A 取旧快照 → B 取新快照并先写 → A 后写旧快照
      → 最终状态文件反而是旧状态（丢新任务、丢更新字段），重启恢复就错了。
      `_LOCK` 是 RLock（`_finish()` 等可能已持锁再调用 `_persist()`），
      把整个「取快照 + 原子写」包进锁里既串行化了写入顺序，也不会自锁。
      写文件只是一个小 JSON（几十 KB 内），持锁时间可接受。
    """
    with _LOCK:
        root = _STATE_ROOT
        if not root:
            return
        jobs = []
        for record in _JOBS.values():
            item = {}
            for key in _PERSIST_FIELDS:
                value = record.get(key)
                item[key] = dict(value) if isinstance(value, dict) else value
            jobs.append(item)
        payload = {"version": 1, "savedAt": _now_str(), "jobs": jobs}

        try:
            _atomic_write_json(_state_path(root), payload)
        except OSError as exc:
            # 落盘失败只是丢历史，不该把正在跑的任务搞挂
            try:
                _append_log(os.path.join(root, "logs",
                                         "webui-state.log"),
                            "⚠️ 任务状态持久化失败：%s" % exc)
            except OSError:
                pass


def _restore_locked():
    """把状态文件里的历史任务读回内存。调用方必须持有 _LOCK。

    ★ 之前是 running / queued 的任务一律标成 interrupted：
      服务重启时它们肯定已经不在跑了，但**不会自动重跑**。
    """
    global _STATE_LOADED
    if _STATE_LOADED:
        return
    _STATE_LOADED = True

    root = _STATE_ROOT
    if not root:
        return
    path = _state_path(root)
    if not os.path.isfile(path):
        return

    try:
        with io.open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError) as exc:
        # 损坏的状态文件不能让它把服务拖死：记一条日志，从空开始
        try:
            with io.open(os.path.join(root, "logs", "webui-state.log"),
                         "a", encoding="utf-8") as fh:
                fh.write("⚠️ 任务状态文件损坏，已忽略：%s（%s）\n"
                         % (path, exc))
        except OSError:
            pass
        return

    if not isinstance(payload, dict):
        return
    raw_jobs = payload.get("jobs")
    if not isinstance(raw_jobs, list):
        return

    restored = 0
    for item in raw_jobs:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        record = dict(item)
        record.setdefault("outputs", {})
        record.setdefault("error", "")
        record.setdefault("message", "")
        record.setdefault("step", "")
        record.setdefault("stepIndex", 0)
        if not isinstance(record.get("outputs"), dict):
            record["outputs"] = {}

        if record.get("state") in (STATE_QUEUED, STATE_RUNNING):
            record["state"] = STATE_INTERRUPTED
            record["message"] = "服务重启，任务已中断（不会自动重跑）"
            record["step"] = ""
            if not record.get("endedAt"):
                record["endedAt"] = _now_str()
            # ★ 同时记下 _ended：否则 elapsedSec 会走 `time.time() - _created`
            #   一直涨（一个"已中断"的任务看起来还在计时）。
            if not record.get("_ended"):
                record["_ended"] = time.time()

        # 内部字段补齐：历史任务不能再运行，只用于展示
        record["_root"] = root
        record["_logAbs"] = os.path.join(root, record.get("logFile") or "")
        record["_cancel"] = threading.Event()
        record["_proc"] = None
        record["_created"] = record.get("_created") or time.time()
        record["_started"] = record.get("_started")
        record["_ended"] = record.get("_ended")
        record["_updated"] = record.get("_updated") or record.get("_ended") or record.get("_started") or record.get("_created")
        record["_partial"] = bool(record.get("_partial"))
        record["_kind"] = record.get("_kind") or "course"
        record["_aiSummary"] = bool(record.get("_aiSummary"))
        record["_expiresAt"] = record.get("_expiresAt") or ""
        record["_taskDir"] = record.get("_taskDir")
        record["_audioRel"] = record.get("_audioRel")
        record["_model"] = record.get("_model") or _configured_whisper_model(root)
        record["_language"] = record.get("_language") or ""
        _JOBS[record["id"]] = record
        restored += 1

    if restored:
        _prune_locked()


def init(root=None):
    """初始化：记录项目根、加载历史状态。

    ★ **不在这里启动 worker 线程**（懒启动，第一次 submit 时才起）。
      原因有两个：
      1. 只浏览笔记、不处理录音的用户，不该凭空多一个阻塞在队列上的线程；
      2. 启动时起线程会让"把 Thread 换成同步替身"的测试直接卡死 ——
         `main()` 调 init() 后就会卡在 `while True: _QUEUE.get()` 里，
         而且只有**单独跑**该测试文件时才复现（全套跑时线程早已由别的用例启动）。
         这正是"单跑红、全套绿"那类最难查的问题。

    server.py 启动时调一次；submit() 也会兜底调用（方便单独测试）。
    """
    global _STATE_ROOT
    if root:
        _STATE_ROOT = os.path.abspath(str(root))
    with _LOCK:
        _restore_locked()


# --------------------------------------------------------------------------
# 串行 worker
# --------------------------------------------------------------------------

def _ensure_worker():
    global _WORKER_STARTED
    with _WORKER_LOCK:
        if _WORKER_STARTED:
            return
        thread = threading.Thread(target=_worker_loop, name="classnote-worker",
                                  daemon=True)
        thread.start()
        _WORKER_STARTED = True


def _worker_loop():
    """唯一的执行线程：一次只跑一个任务（GPU 只有一张）。"""
    while True:
        job_id = _QUEUE.get()
        try:
            _worker(job_id)
        except Exception as exc:                       # noqa: BLE001
            # 兜底：任何意外都不能让 worker 线程死掉，否则队列就卡住了
            try:
                _finish(job_id, STATE_FAILED, "内部错误",
                        error="worker 异常：%s" % exc)
            except Exception:                          # noqa: BLE001
                pass
        finally:
            try:
                _QUEUE.task_done()
            except ValueError:
                pass


def queue_depth():
    """当前排队中的任务数（供状态展示/测试用）。"""
    return _QUEUE.qsize()


# --------------------------------------------------------------------------
# 流水线执行
# --------------------------------------------------------------------------

def _transcribe_device_and_compute(root, record):
    """返回 (device, compute, fallback_reason)；CUDA 不可用时自动回退 CPU int8。"""
    device = record.get("_device") or _configured_whisper_device(root)
    compute = record.get("_compute") or _effective_compute_type(root, device)
    reason = _device_unavailable_reason(device)
    if reason:
        return "cpu", "int8", reason
    if device == "cpu" and compute in _CUDA_ONLY_COMPUTE:
        compute = "int8"
    return device, compute, ""


def _transcribe_command(record, python_exe, src_dir, work_audio, device, compute):
    return [
        python_exe,
        os.path.join(src_dir, "transcribe.py"),
        work_audio,
        "--vad", "off",                                   # 课堂录音不做静音过滤
        "--language", record.get("_language") or "zh",     # 中英混排的课必须 auto
        "--model", record.get("_model") or _configured_whisper_model(record["_root"]),
        "--device", device,
        "--compute", compute,
        "--out-dir", record["_transcriptDir"],
        "--formats", "txt,srt,json",
    ]


def _run_job(record):
    """在后台线程里依次跑完五步。任何异常都由调用方 _worker 兜底转成 failed。"""
    job_id = record["id"]
    root = record["_root"]
    log_abs = record["_logAbs"]
    python_exe = _python_exe(root)
    src_dir = source_dir(root)

    txt_path = record["_txtPath"]
    srt_path = record["_srtPath"]
    json_path = record["_jsonPath"]

    _append_log(log_abs, "=" * 66)
    _append_log(log_abs, "任务 %s" % job_id)
    _append_log(log_abs, "音频 %s" % record["_audioPath"])
    _append_log(log_abs, "任务类型 %s" % record.get("_kind", "course"))
    if record.get("_kind") == "course":
        _append_log(log_abs, "课程 %s（id=%s）"
                    % (record["courseName"], record["courseId"]))
    _append_log(log_abs, "语言 %s（%s）"
                % (record["_language"], record.get("_languageSource") or "课程配置"))
    _append_log(log_abs, "输出 %s" % record["_noteRel"])
    _append_log(log_abs, "=" * 66)

    # ---------------- 第 0 步：音频体检 ----------------
    _check_cancel(record)
    _set_step(record, STEP_PROBE, 0, "正在体检音频…")
    _probe_audio(record, python_exe, src_dir)

    # ---------------- 第 1 步：音量归一化 ----------------
    _check_cancel(record)
    volume_db = record.get("_volumeDb")
    if _should_normalize(volume_db):
        prepare_message = "正在归一化音量…"
    elif volume_db is None:
        prepare_message = "音量未知，跳过归一化"
    else:
        prepare_message = "音量正常，跳过归一化"
    _set_step(record, STEP_PREPARE, 1, prepare_message)
    work_audio = _prepare_audio(record, python_exe, src_dir)
    if record.get("_normalized"):
        _append_log(log_abs, "转写使用音频：归一化文件 %s"
                    % _rel_path(root, work_audio))
    else:
        if volume_db is None:
            _append_log(log_abs, "音量未知，跳过归一化")
        elif _should_normalize(volume_db):
            _append_log(log_abs, "归一化未生效，用原音频继续转写")
        else:
            _append_log(log_abs, "音量正常（%.1f dB），不做归一化" % volume_db)
        _append_log(log_abs, "转写使用音频：原音频 %s"
                    % _rel_path(root, work_audio))

    # ---------------- 第 2 步：转写 ----------------
    _check_cancel(record)
    _set_step(record, STEP_TRANSCRIBE, 2, "正在转写…")
    if not os.path.isfile(work_audio):
        # 用户提交了不存在的路径（或文件已被移走）：直接失败，不启动 GPU 子进程
        raise RuntimeError("音频文件不存在：%s" % work_audio)

    device, compute, fallback_reason = _transcribe_device_and_compute(root, record)
    if fallback_reason:
        _append_log(log_abs, "%s；自动回退 CPU int8 转写" % fallback_reason)
    transcribe_cmd = _transcribe_command(
        record, python_exe, src_dir, work_audio, device, compute)
    returncode = _run_command(record, transcribe_cmd, TRANSCRIBE_TIMEOUT_SEC, "转写")
    if returncode != 0:
        hint = _log_tail_hint(record["_logAbs"])
        raise RuntimeError("转写失败（返回码 %d），详见 %s%s"
                           % (returncode, record["logFile"],
                              ("。最后输出：%s" % hint) if hint else ""))
    missing = [p for p in (txt_path, srt_path, json_path)
               if not os.path.isfile(p)]
    if missing:
        raise RuntimeError("转写结束但缺少产物：%s"
                           % "、".join(os.path.basename(p) for p in missing))

    # ---------------- 第 3 步：清理幻觉 ----------------
    _check_cancel(record)
    _set_step(record, STEP_CLEAN, 3, "正在清理转写稿…")
    stats = clean_hallucinations(txt_path, srt_path, json_path)
    _append_log(log_abs,
                "清理幻觉：txt 删 %d 行 / srt 删 %d 块 / json 删 %d 段"
                % (stats["txtRemoved"], stats["srtRemoved"],
                   stats["jsonRemoved"]))
    counts = (stats["txtSegments"], stats["srtSegments"], stats["jsonSegments"])
    if counts[0] != counts[1] or counts[1] != counts[2]:
        # 理论上一一对应；真不一致也不中断（整理只用 txt），但要在日志里留痕
        _append_log(log_abs, "⚠️ 三种格式段数不一致：txt=%s srt=%s json=%s（继续整理）"
                    % counts)
    else:
        _append_log(log_abs, "三种格式段数一致：%s" % (counts[0],))

    if record.get("_kind") == "standalone":
        outputs = {
            "transcript": _rel_path(root, txt_path),
            "srt": _rel_path(root, srt_path),
            "json": _rel_path(root, json_path),
        }
        with _LOCK:
            current = _JOBS.get(job_id)
            if current is not None:
                current["outputs"] = dict(outputs)
        if record.get("_aiSummary"):
            _check_cancel(record)
            _set_step(record, STEP_SUMMARIZE, 4, "正在生成 AI 总结…")
            _summarize_standalone(record, txt_path)
            outputs["summary"] = _rel_path(root, os.path.join(record["_taskDir"], "summary.md"))
        with _LOCK:
            current = _JOBS.get(job_id)
            if current is not None:
                current["outputs"] = outputs
        _finish(job_id, STATE_DONE, "完成")
        return

    # ---------------- 第 4 步：整理笔记 ----------------
    _check_cancel(record)
    _set_step(record, STEP_SUMMARIZE, 4, "正在整理笔记…")
    summarize_cmd = [
        python_exe,
        os.path.join(src_dir, "summarize.py"),
        txt_path,
        "--course", record["courseId"],
        # ★ summarize.py 默认**不覆盖**已有笔记（它可能被手工改过）。
        #   任务重跑是明确的"重做"意图，所以这里显式要求覆盖。
        "--force",
    ]
    returncode = _run_command(record, summarize_cmd, SUMMARIZE_TIMEOUT_SEC, "整理")
    if returncode != 0:
        hint = _log_tail_hint(record["_logAbs"])
        raise RuntimeError("整理失败（返回码 %d），详见 %s%s"
                           % (returncode, record["logFile"],
                              ("。最后输出：%s" % hint) if hint else ""))

    # summarize.py 按「转写稿 stem + _笔记.md」命名，但它会去掉 stem 末尾的
    # 「_带时间戳 / _ts」辅助后缀（见 summarize.py 的 stem = re.sub(...)），
    # 所以音频名恰好带这种后缀时产物会换名 —— 这里按主/备两个名字探测。
    note_abs = record["_noteAbs"]
    if not os.path.isfile(note_abs):
        alt_abs = record["_noteAltAbs"]
        if alt_abs and os.path.isfile(alt_abs):
            note_abs = alt_abs
    if not os.path.isfile(note_abs):
        raise RuntimeError("整理结束但没找到笔记文件（期望 %s）" % record["_noteRel"])
    note_rel = _rel_path(root, note_abs)

    # ★ 截断判定：summarize.py 在 finish_reason == "length" 时会打印固定标记
    #   `FINISH_REASON=length`。任务仍然算 done（笔记本身有效），
    #   但要带上 partial 标记 —— 否则用户会以为拿到的是完整笔记。
    # 与其它状态字段一致：修改记录字段时持锁（`_finish` 随后也会落盘）
    with _LOCK:
        record["_partial"] = _log_has_marker(log_abs, "FINISH_REASON=length")
    if record["_partial"]:
        _append_log(log_abs, "⚠️ 笔记被 max_tokens 截断，状态标记为 partial")

    # ---------------- 完成 ----------------
    with _LOCK:
        current = _JOBS.get(job_id)
        if current is not None:
            current["outputs"] = {"note": note_rel}
    _append_log(log_abs, "笔记已写入：%s" % note_rel)
    _finish(job_id, STATE_DONE, "完成")


def _worker(job_id):
    """后台线程入口：把 queued 变 running，跑流水线，把异常转成 failed/cancelled。"""
    with _LOCK:
        record = _JOBS.get(job_id)
        if record is None:
            return
        # 排队期间就被取消了：不必再启动任何东西
        cancelled_before_start = record["_cancel"].is_set()
        if not cancelled_before_start:
            record["state"] = STATE_RUNNING
            record["startedAt"] = _now_str()
            record["_started"] = time.time()
            record["_updated"] = time.time()
            record["step"] = STEP_PROBE
            record["stepIndex"] = 0
            record["message"] = "正在体检音频…"

    if cancelled_before_start:
        _finish(job_id, STATE_CANCELLED, "已取消")
        return

    _persist()

    _append_log(record["_logAbs"], "任务开始执行")
    try:
        _run_job(record)
    except _JobCancelled:
        _finish(job_id, STATE_CANCELLED, "已取消")
    except Exception as exc:                       # noqa: BLE001
        _finish(job_id, STATE_FAILED, "失败", error=_describe_error(exc))


# --------------------------------------------------------------------------
# 内存管理
# --------------------------------------------------------------------------

def _prune_locked():
    """内存里每个 kind 最多保留 MAX_JOBS 个任务；超出时先丢最旧的已结束任务。

    调用方必须已持有 _LOCK。正在排队/运行的任务不会被丢掉（丢了就查不到状态了），
    所以如果同时有 50+ 个任务在跑，允许暂时超出上限。

    ★ 两个修正（审计发现）：
      1. 旧写法用全局 `len(_JOBS)` 判断、却只淘汰非 standalone 的终态记录：
         30 天内 50 个单录音任务就会占满名额，把课程任务历史挤光。
         现在按 kind 各自限量（课程 50 + 单录音 50）。
      2. `interrupted`（重启后中断）不在 TERMINAL_STATES 里，旧写法永远淘汰不掉。
         现在把它视为可淘汰的终态。
    """
    prunable = TERMINAL_STATES + (STATE_INTERRUPTED,)
    for kind in ("course", "standalone"):
        while True:
            ids = [jid for jid, rec in _JOBS.items()
                   if rec.get("_kind", "course") == kind]
            if len(ids) <= MAX_JOBS:
                break
            victim = None
            for jid in ids:                 # dict 保序：越早提交越靠前
                if _JOBS[jid]["state"] in prunable:
                    victim = jid
                    break
            if victim is None:
                break
            del _JOBS[victim]


def _new_job_id_locked():
    """生成 job_id，形如 job-20261201-190500-ab12（时间 + 4 位随机十六进制）。

    调用方必须已持有 _LOCK（同时保证同一进程内不重号）。
    """
    while True:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        job_id = "job-%s-%s" % (stamp, uuid.uuid4().hex[:4])
        if job_id not in _JOBS:
            return job_id


# --------------------------------------------------------------------------
# 公开接口
# --------------------------------------------------------------------------

def submit(root, audio_path, course_id, language=None, model=None, device=None):
    """提交一个处理任务，立刻返回 job_id（字符串）。

    后台线程执行，不阻塞调用方。课程 id 找不到、language 非法时**同步**抛
    ValueError（参数错误应该马上告诉用户）；音频不存在这类运行期错误则让任务
    进入 failed 状态，通过 status() 的 error 字段回报。

    参数
    ----
    root       : classnote 项目根目录（里面有 src/、courses.yaml、data/）
    audio_path : 音频文件路径（可以是相对路径，内部会转成绝对路径）
    course_id  : courses.yaml 里的课程 id（英文标识，如 safety-education）
    language   : 可选，覆盖 courses.yaml 里的语言配置；"auto" 或 Whisper
                 语言代码（zh / en / ja …）。None 或空串表示沿用课程配置。
                 实际使用的语言会写进 status()["language"] 并传给
                 transcribe.py 的 --language。
    """
    if not root:
        raise ValueError("root 不能为空")
    root = os.path.abspath(str(root))
    if not os.path.isdir(root):
        raise ValueError("项目根目录不存在：%s" % root)

    if not audio_path:
        raise ValueError("audio_path 不能为空")
    # 记录项目根 + 加载历史状态（幂等）
    init(root)

    audio_path = os.path.abspath(str(audio_path))
    if not os.path.isfile(audio_path):
        raise ValueError("音频文件不存在或不是普通文件：%s" % audio_path)
    audio_name = os.path.basename(audio_path)
    if not audio_name:
        raise ValueError("audio_path 不是文件路径：%s" % audio_path)
    stem = os.path.splitext(audio_name)[0]
    if not stem:
        raise ValueError("音频文件名不合法：%s" % audio_name)

    if not isinstance(course_id, str) or not course_id.strip():
        raise ValueError("course_id 必须是非空字符串")
    course_id = course_id.strip()

    # 课程解析：找不到 id 直接抛 ValueError（同步失败，不留半成品任务）
    course = _course_info(root, course_id)
    data_dir = course["dataDir"]

    # 语言：网页传了就用网页的，没传（None/空串）就沿用 courses.yaml 的配置；
    # 非法值在这里同步抛 ValueError，不让它跑到转写步骤才失败。
    actual_language = _normalize_language(language, course["language"])
    actual_model = _validate_task_model(root, model)
    if device is not None and str(device).strip():
        actual_device, actual_compute = validate_device_choice(root, device)
    else:
        actual_device = _configured_whisper_device(root)
        actual_compute = _effective_compute_type(root, actual_device)
    _check_disk_space(root, audio_path)
    overridden = bool(isinstance(language, str) and language.strip())
    language_source = "本次提交覆盖" if overridden else "课程配置"

    # 路径约定（与 watch_inbox.py / summarize.py 完全一致）：
    #   转写稿 → transcripts/<课程 data_dir>/<音频名>.txt|.srt|.json
    #   笔记   → data/<课程 data_dir>/notes/<音频名>_笔记.md
    transcript_dir = os.path.join(root, "transcripts", data_dir)
    notes_dir = os.path.join(root, "data", data_dir, "notes")
    txt_path = os.path.join(transcript_dir, stem + ".txt")
    srt_path = os.path.join(transcript_dir, stem + ".srt")
    json_path = os.path.join(transcript_dir, stem + ".json")
    note_abs = os.path.join(notes_dir, stem + "_笔记.md")
    note_rel = _rel_path(root, note_abs)
    # 备用名：转写稿 stem 末尾若带「_带时间戳 / _ts」，summarize.py 产物会去掉它
    alt_stem = re.sub(r"_(带时间戳|ts)$", "", stem)
    note_alt_abs = (os.path.join(notes_dir, alt_stem + "_笔记.md")
                    if alt_stem and alt_stem != stem else None)

    # 日志目录先建好，保证 status() 里的 logFile 从一开始就指向真实文件
    log_dir = os.path.join(root, "logs")
    os.makedirs(log_dir, exist_ok=True)
    os.makedirs(transcript_dir, exist_ok=True)

    with _LOCK:
        job_id = _new_job_id_locked()
        # 相对项目根的 POSIX 风格路径，前端直接展示/拼接即可
        log_rel = "logs/webui-%s.log" % job_id
        log_abs = os.path.join(log_dir, "webui-%s.log" % job_id)
        # 归一化音频的工作目录：.cache/audio/webui/<job_id>/<原音频文件名>
        # （保留原文件名，产物命名才能和预期对上）
        work_dir = os.path.join(root, ".cache", "audio", "webui", job_id)
        record = {
            "id": job_id,
            "state": STATE_QUEUED,
            "step": "",
            "stepIndex": 0,
            "message": "排队中…",
            "audio": audio_name,
            "courseId": course_id,
            "courseName": course["name"],
            "logFile": log_rel,
            "outputs": {},
            "error": "",
            "startedAt": "",
            "endedAt": "",
            # ---- 以下下划线开头的是内部字段，不进 status() ----
            "_root": root,
            "_audioPath": audio_path,
            # ★ 必须持久化音频位置，否则重启后 retry_job 拼不出音频路径
            #   （恢复出来的记录没有 _audioPath，只能靠 _audioRel 还原）。
            "_audioRel": _rel_path(root, audio_path),
            # 本次实际使用的语言（网页覆盖 > 课程配置）；status() 里公开为 language
            "_language": actual_language,
            "_model": actual_model,
            "_device": actual_device,
            "_compute": actual_compute,
            "_languageSource": language_source,
            # probe 结果（status() 里公开为 audioInfo）；probe 跑之前是空值
            "_volumeDb": None,
            "_duration": "",
            "_sampleRate": "",
            "_normalized": False,
            # 笔记是否被 max_tokens 截断（status() 里公开为 partial）
            "_partial": False,
            "_workAudioPath": audio_path,      # 转写实际读取的音频（可能被归一化替换）
            "_workDir": work_dir,
            "_transcriptDir": transcript_dir,
            "_txtPath": txt_path,
            "_srtPath": srt_path,
            "_jsonPath": json_path,
            "_noteAbs": note_abs,
            "_noteRel": note_rel,
            "_noteAltAbs": note_alt_abs,
            "_logAbs": log_abs,
            "_created": time.time(),
            "_started": None,
            "_ended": None,
            "_cancel": threading.Event(),
            "_proc": None,
            # 模块 6：课程任务也有 30 天保留期（只针对**记录 / 专属日志 / 临时工作目录**；
            # 正式笔记、原音频、转写稿永远不随任务删除 —— 见 delete_job / cleanup_expired）
            "_kind": "course",
            "_expiresAt": _expiry_iso(),
            "_updated": time.time(),
        }
        _recheck_model_available(root, actual_model)
        _JOBS[job_id] = record

    _append_log(log_abs, "任务已提交：%s（课程 %s）"
                % (audio_name, course["name"]))
    _append_log(log_abs, "语言：%s（%s）" % (actual_language, language_source))
    _append_log(log_abs, "转写稿目录：%s" % transcript_dir)

    # ★ 入队而不是直接起线程：只有一个 GPU，串行执行才是对的。
    #   队列满了就明确拒绝 —— 让用户知道"没排上"，而不是假装接受了。
    try:
        _QUEUE.put_nowait(job_id)
    except queue.Full:
        with _LOCK:
            _JOBS.pop(job_id, None)
            # 记录在入队前已进过 _JOBS：若期间别的线程 _persist 过，状态文件里会有这条
            # 被拒任务（重启后变成 ghost / interrupted）。回滚与重新落盘在同一把锁内，
            # 避免留下 ghost；也不能在失败时顺带剪掉旧历史（_prune_locked 在入队成功后）。
            _persist()
        raise JobQueueFull(
            "排队已满（最多 %d 个任务），请等前面的任务跑完再提交"
            % MAX_QUEUED_JOBS)
    with _LOCK:
        # ★ 剪枝放在入队成功之后：入队失败要回滚记录，不能顺带剪掉无关的旧历史
        _prune_locked()
    _ensure_worker()
    _persist()
    return job_id


def _summarize_standalone(record, transcript_path):
    """生成不绑定课程的通用总结；只读取本任务的转写稿。"""
    src_dir = os.path.join(record["_root"], "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    import summarize
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import secrets_store
    dotenv, dotenv_path = summarize.load_project_dotenv()
    api_key = secrets_store.load_api_key()
    if not api_key:
        api_key, _source = summarize.resolve_api_key(None, dotenv, dotenv_path)
    if not api_key:
        raise RuntimeError("尚未配置 DeepSeek API Key；可关闭 AI 总结后仅获取转写稿")
    model, _ = summarize.resolve_setting(None, "DEEPSEEK_MODEL", dotenv,
                                         summarize.DEFAULT_MODEL)
    base_url, _ = summarize.resolve_setting(None, "DEEPSEEK_BASE_URL", dotenv,
                                             summarize.DEFAULT_BASE_URL)
    with io.open(transcript_path, encoding="utf-8") as fh:
        transcript = fh.read()
    if not transcript.strip():
        raise RuntimeError("转写稿为空，无法生成总结")
    system = ("你是中文录音整理助手。根据转写稿生成准确、结构清晰的中文总结；"
              "不确定之处明确标注，不补造信息。输出 Markdown，含标题、摘要、要点和待办事项。")
    response = summarize.call_api(
        api_key, model, system,
        "请整理以下录音转写稿。\n\n" + transcript,
        max_tokens=4096, temperature=0.2,
        api_url=base_url.rstrip("/") + "/chat/completions")
    try:
        content = response["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("AI 总结服务返回格式异常") from None
    summary_path = os.path.join(record["_taskDir"], "summary.md")
    with io.open(summary_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content.rstrip() + "\n")


def submit_standalone(root, audio_path, language="auto", ai_summary=False,
                      model=None, device=None):
    """创建独立录音任务，所有输入和产物归档到独立的 30 天任务目录。"""
    if not root or not os.path.isdir(root):
        raise ValueError("项目根目录不存在")
    root = os.path.abspath(str(root))
    source = os.path.abspath(str(audio_path or ""))
    if not os.path.isfile(source):
        raise ValueError("音频文件不存在")
    actual_language = _normalize_language(language, "auto")
    actual_model = _validate_task_model(root, model)
    if device is not None and str(device).strip():
        actual_device, actual_compute = validate_device_choice(root, device)
    else:
        actual_device = _configured_whisper_device(root)
        actual_compute = _effective_compute_type(root, actual_device)
    _check_disk_space(root, source)
    init(root)
    with _LOCK:
        job_id = _new_job_id_locked()
    task_dir = os.path.join(root, ".cache", "standalone", job_id)
    os.makedirs(task_dir, exist_ok=False)
    audio_dir = os.path.join(task_dir, "audio")
    transcript_dir = os.path.join(task_dir, "transcripts")
    os.makedirs(audio_dir)
    os.makedirs(transcript_dir)
    audio_name = os.path.basename(source)
    archived_audio = os.path.join(audio_dir, audio_name)
    try:
        shutil.copy2(source, archived_audio)
    except OSError:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise
    stem = os.path.splitext(audio_name)[0]
    log_rel = ".cache/standalone/%s/task.log" % job_id
    log_abs = os.path.join(task_dir, "task.log")
    now = time.time()
    expires_at = datetime.datetime.fromtimestamp(
        now + RETENTION_DAYS * 86400).isoformat(timespec="seconds")
    record = {
        "id": job_id, "state": STATE_QUEUED, "step": "", "stepIndex": 0,
        "message": "排队中…", "audio": audio_name, "courseId": "",
        "courseName": "单录音处理", "logFile": log_rel, "outputs": {},
        "error": "", "startedAt": "", "endedAt": "",
        "_root": root, "_audioPath": archived_audio, "_language": actual_language,
        "_languageSource": "本次提交", "_volumeDb": None, "_duration": "",
        "_model": actual_model, "_device": actual_device, "_compute": actual_compute,
        "_sampleRate": "", "_normalized": False, "_partial": False,
        "_workAudioPath": archived_audio,
        "_workDir": os.path.join(task_dir, "normalized"),
        "_transcriptDir": transcript_dir,
        "_txtPath": os.path.join(transcript_dir, stem + ".txt"),
        "_srtPath": os.path.join(transcript_dir, stem + ".srt"),
        "_jsonPath": os.path.join(transcript_dir, stem + ".json"),
        "_noteAbs": "", "_noteRel": "", "_noteAltAbs": None,
        "_logAbs": log_abs, "_created": now, "_started": None, "_ended": None,
        "_cancel": threading.Event(), "_proc": None,
        "_kind": "standalone", "_aiSummary": bool(ai_summary),
        "_expiresAt": expires_at, "_taskDir": task_dir,
        "_audioRel": _rel_path(root, archived_audio),
        "_updated": now,
    }
    try:
        with _LOCK:
            _recheck_model_available(root, actual_model)
            _JOBS[job_id] = record
    except ValueError:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise
    # 上传暂存文件已复制进独立任务目录，可立即移除，避免重复占用磁盘。
    upload_root = os.path.abspath(os.path.join(root, ".cache", "uploads"))
    try:
        if os.path.commonpath([upload_root, source]) == upload_root:
            os.unlink(source)
    except (OSError, ValueError):
        pass
    _append_log(log_abs, "独立录音任务已提交：%s；AI 总结：%s"
                % (audio_name, "开启" if ai_summary else "关闭"))
    try:
        _QUEUE.put_nowait(job_id)
    except queue.Full:
        with _LOCK:
            _JOBS.pop(job_id, None)
            # ★ 先在锁内纠正状态文件（避免 ghost），再慢慢清理任务目录：
            #   旧顺序先 rmtree 再 _persist，大音频 rmtree 期间崩溃会把 ghost 留成 interrupted。
            _persist()
        shutil.rmtree(task_dir, ignore_errors=True)
        raise JobQueueFull("排队已满（最多 %d 个任务），请稍后再试" % MAX_QUEUED_JOBS)
    with _LOCK:
        # ★ 剪枝放在入队成功之后：失败回滚不能顺带剪掉旧历史
        _prune_locked()
    _ensure_worker()
    _persist()
    return job_id


def _audit_log(root, text):
    """把清理/拒绝动作记到 logs/webui-cleanup.log（失败就算了，不影响主流程）。"""
    try:
        folder = os.path.join(root, "logs")
        os.makedirs(folder, exist_ok=True)
        with io.open(os.path.join(folder, "webui-cleanup.log"), "a",
                     encoding="utf-8") as fh:
            fh.write("%s %s\n" % (_now_str(), text))
    except OSError:
        pass


def _task_dir_owned(root, job_id, task_dir):
    """判断 task_dir 是不是**这个任务自己的**目录：`<root>/.cache/standalone/<job_id>`。

    ★ 为什么必须校验：任务目录的绝对路径来自状态文件（jobs-state.json）。
      状态文件可能被改坏、项目可能被整体搬到别的路径（旧绝对路径残留）——
      只做 `rmtree` 而不校验归属的话，清理器就会递归删除项目外的任意目录，
      或者删掉 `<root>/data` 这种课程笔记目录（真实的数据丢失）。

    四道校验（缺一不可）：
      1. job_id 过严格白名单（挡 `../../evil`、`" "` 这类）；
      2. 期望路径与实际路径的**每一层**都不能是符号链接 / NTFS Junction
         （只查 islink 挡不住 Junction：islink 对 Junction 返回 False，
          而 realpath 会跟进去，于是 `_taskDir = <root>/data` 也能"相等"）；
      3. 期望路径的 realpath 必须仍在 `.cache/standalone` 之下；
      4. 记录的 task_dir realpath 必须 == 期望路径 realpath。
    """
    if not root or not task_dir or not job_id:
        return False
    if not _safe_job_id(job_id):
        return False
    expected_raw = os.path.join(root, ".cache", "standalone", str(job_id))
    raw = os.path.abspath(str(task_dir))
    if _has_reparse_in_path(root, expected_raw):
        return False
    if _has_reparse_in_path(root, raw):
        return False
    expected = os.path.realpath(expected_raw)
    base = os.path.realpath(os.path.join(root, ".cache", "standalone"))
    try:
        if os.path.commonpath([base, expected]) != base:
            return False
    except ValueError:
        return False
    return os.path.realpath(raw) == expected


def _remove_course_task_artifacts(root, job_id):
    """删掉课程任务的**专属**临时产物：专属日志 + 归一化工作目录。

    ★ 绝不碰正式产物：`data/<课>/notes/*.md`（笔记）、`transcripts/<课>/`
      （转写稿）、`audio/<课>/`（原音频）都是用户资产 —— 可能被手工编辑、
      可能被别的任务/笔记共享，绝不能因为"删任务记录"就删掉。

    只删两样按 job_id 命名、只属于这个任务的东西：
        <root>/logs/webui-<id>.log
        <root>/.cache/audio/webui/<id>/
    路径**从 root + job_id 重新算**，不信任状态文件里存的路径
    （状态文件被改坏时，存的值可能指向 data/ 或项目外）。
    日志/工作目录路径上任何一层是符号链接 / Junction 时同样拒绝
    （父目录被换成 Junction 会跟着进到目标目录）。
    目录/日志不存在视作已清理；被 Windows 占用时抛 OSError 交给调用方。
    返回 False 表示路径不安全（什么都没删）。
    """
    if not _course_artifacts_ok(root, job_id):
        return False
    log_path, work_dir = _course_artifacts_paths(root, job_id)
    try:
        if os.path.isfile(log_path):
            os.unlink(log_path)
    except FileNotFoundError:
        pass
    try:
        if os.path.isdir(work_dir):
            shutil.rmtree(work_dir)
    except FileNotFoundError:
        pass
    return True


def cleanup_expired(root):
    """清理超过 30 天的任务记录（课程 + 单录音）与未认领的临时缓存。

    删除范围（模块 6）：
      · 单录音任务：整个 `.cache/standalone/<id>/` + 记录；
      · 课程任务：记录 + 专属日志 + 临时工作目录；**不删**笔记/转写稿/原音频。
    没有 `_expiresAt` 的旧记录按 `_created` 兜底（等价于创建后 30 天到期）。
    """
    root = os.path.abspath(str(root))
    cutoff = time.time() - RETENTION_DAYS * 86400
    changed = False
    expired_records = []
    with _LOCK:
        for job_id, record in list(_JOBS.items()):
            # 只有终态（含重启后的 interrupted）才会过期；排队/运行中的不碰
            if record["state"] not in TERMINAL_STATES + (STATE_INTERRUPTED,):
                continue
            try:
                expired = datetime.datetime.fromisoformat(record.get("_expiresAt") or "") <= datetime.datetime.now()
            except ValueError:
                expired = float(record.get("_created") or time.time()) <= cutoff
            if expired:
                expired_records.append((job_id, record))
    for job_id, record in expired_records:
        root_rec = record.get("_root") or root
        kind = record.get("_kind", "course")
        if kind == "standalone":
            task_dir = record.get("_taskDir")
            # ★ 只删「本任务自己的目录」。见 _task_dir_owned 的注释：
            #   状态文件陈旧/损坏时，未校验的 rmtree 会删到项目外或 data/。
            if task_dir and _task_dir_owned(root_rec, job_id, task_dir):
                # 删**规范路径**（root+id 重算），不直接用记录里的字符串
                target_dir = os.path.join(root_rec, ".cache", "standalone", job_id)
                try:
                    shutil.rmtree(target_dir)
                except FileNotFoundError:
                    # 目录本来就不在了（用户手工清过缓存 / 项目搬迁）——
                    # 这视作"已清理"，不能把记录永远留在列表里。
                    pass
                except OSError:
                    # 真被占用（Windows 上常见）：保留记录，下轮再试
                    continue
            elif task_dir:
                _audit_log(root_rec,
                           "拒绝清理不属于任务 %s 的目录：%s" % (job_id, task_dir))
        else:
            # 课程任务：只清记录 + 专属日志 + 临时工作目录；正式产物一律保留
            try:
                if not _remove_course_task_artifacts(root_rec, job_id):
                    _audit_log(root_rec,
                               "清理任务 %s 时发现不安全的 job id，未删除任何文件" % job_id)
            except OSError:
                continue                      # 日志/目录被占用：保留记录，下轮再试
        with _LOCK:
            if _JOBS.get(job_id) is record:
                del _JOBS[job_id]
                changed = True
    # ★ 正在跑的任务目录不参与"孤儿扫描"：
    #   扫描只按目录 mtime 判断，而运行中的任务目录 mtime 也可能很旧
    #   （长时间转写不写文件），不能因为"看着旧"就把人家的活儿删了。
    with _LOCK:
        active_ids = {jid for jid, rec in _JOBS.items()
                      if rec.get("state") in (STATE_QUEUED, STATE_RUNNING)}

    def _sweep_orphan_dirs(parent):
        # 父目录本身或它上面的路径是符号链接 / Junction 时不做扫描：
        # 否则 `os.listdir` 会列到目标目录里，把别人的文件当"孤儿"删掉。
        if not os.path.isdir(parent) or _has_reparse_in_path(root, parent):
            return
        # 父目录本身也可能是重解析点（_has_reparse_in_path 已含目标层，这里再兜一次）
        if _is_reparse_point(parent):
            return
        for name in os.listdir(parent):
            if name in active_ids:
                continue
            path = os.path.join(parent, name)
            try:
                if (os.path.isdir(path) and not _is_reparse_point(path)
                        and os.path.getmtime(path) <= cutoff):
                    shutil.rmtree(path)
            except OSError:
                continue

    # 单录音任务目录 + 课程任务的归一化工作目录（都属于可再生的临时产物）
    _sweep_orphan_dirs(os.path.join(root, ".cache", "standalone"))
    _sweep_orphan_dirs(os.path.join(root, ".cache", "audio", "webui"))

    uploads = os.path.join(root, ".cache", "uploads")
    if os.path.isdir(uploads):
        for name in os.listdir(uploads):
            path = os.path.join(uploads, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) <= cutoff:
                    os.unlink(path)
            except OSError:
                continue
    if changed:
        _persist()


def delete_job(job_id):
    """删除一个已结束的任务记录及其**专属**产物（课程任务 + 单录音任务）。

    规则（模块 6）：
      · 只有终态（done / failed / cancelled / interrupted）可删；
        queued / running 返回 False（调用方映射 409）。
      · 单录音任务：删记录 + `.cache/standalone/<id>/`（归档音频/转写/总结/日志）。
      · 课程任务：删记录 + 专属日志 `logs/webui-<id>.log` + 临时工作目录
        `.cache/audio/webui/<id>/`；**不删** `data/` 下的笔记、`transcripts/` 下
        的转写稿、`audio/` 下的原音频 —— 它们是正式产物，可能被手工编辑或
        被别的任务/笔记共享，归属无法证明时一律保留。
      · 路径从 root + job_id 重算，不信任状态文件里存的绝对路径；
        路径上有符号链接 / NTFS Junction 时拒绝删除。
      · 先删产物、成功后再移除记录并落盘：删除失败（如 Windows 占用）时
        记录原样保留，下次重试即可；不会出现"记录丢了但文件还在"或反之。
    """
    with _LOCK:
        record = _JOBS.get(job_id)
        if not record:
            return False
        if record["state"] not in TERMINAL_STATES + (STATE_INTERRUPTED,):
            return False
        kind = record.get("_kind", "course")
        root = record["_root"]
        if kind == "standalone":
            task_dir = record.get("_taskDir")
            if not task_dir:
                return False
            # ★ 只允许删「这个任务自己的 .cache/standalone/<id>」。
            #   原来只校验"在项目根内"，于是状态文件被改成 <root>/data 时
            #   会递归删掉课程笔记、原音频和转写稿。
            if not _task_dir_owned(root, job_id, task_dir):
                return False
            # 删除用规范路径（root+id 重算），不直接用记录里的字符串
            target_dir = os.path.join(root, ".cache", "standalone", job_id)
        elif not _course_artifacts_ok(root, job_id):
            # id 不安全，或 logs / .cache 路径上有符号链接 / Junction：拒绝删除
            return False

    # ★ 锁外删文件（不持锁做 I/O）。注意**先不再从 _JOBS 里删记录**：
    #   旧写法是"锁内 del → 锁外 rmtree → 失败再放回"；放回前若有别的线程
    #   `_persist()`，状态文件就会丢掉这条记录，且放回后也不会再落盘。
    #   现在删失败时记录压根没动过，下一次删除/清理直接重试即可。
    try:
        if kind == "standalone":
            try:
                shutil.rmtree(target_dir)
            except FileNotFoundError:
                pass                           # 目录已不在 → 删除成功
        else:
            if not _remove_course_task_artifacts(root, job_id):
                return False
    except OSError:
        raise                                  # 占用：记录保留，由调用方映射错误

    with _LOCK:
        current = _JOBS.get(job_id)
        if current is record:
            del _JOBS[job_id]
    _persist()
    return True


def retry_job(job_id):
    """以原参数重新排队一个已失败或中断的任务。"""
    with _LOCK:
        record = _JOBS.get(job_id)
        if not record or record["state"] not in (STATE_FAILED, STATE_INTERRUPTED):
            return None
        root = record["_root"]
        audio_path = record.get("_audioPath") or os.path.join(root, record.get("_audioRel") or "")
        kind = record.get("_kind", "course")
        language = record.get("_language") or "auto"
        course_id = record.get("courseId")
        ai_summary = record.get("_aiSummary", False)
        model = record.get("_model")
        # ★ 只有**内建模型 id** 才能作为显式 model 传回去。
        #   如果课程配置写的是路径形式（如 models/faster-whisper-custom），
        #   记录里的 _model 就是这个路径；再当"显式 model"传会被
        #   _validate_task_model 的"不在支持列表"检查拒绝，导致重试必然失败。
        #   路径形式本来就由 courses.yaml 的 defaults 解析，传 None 即可复现原行为。
        if model and model not in {item["id"] for item in WHISPER_MODEL_CATALOG}:
            model = None
    if kind == "standalone":
        return submit_standalone(root, audio_path, language, ai_summary, model)
    return submit(root, audio_path, course_id, language, model)


def status(job_id):
    """返回该任务的当前状态；job_id 不存在时抛 KeyError。"""
    with _LOCK:
        record = _JOBS.get(job_id)
        if record is None:
            raise KeyError(job_id)
        return _snapshot(record)


def list_jobs(limit=20, kind=None):
    """返回最近的任务状态列表，最新的在前。limit 为最多返回条数。

    kind="course" / "standalone" 时只返回对应类型的任务（模块 6 的课程任务列表用）。
    """
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = 20
    if count <= 0:
        return []
    with _LOCK:
        records = sorted(_JOBS.values(), key=lambda r: r["_created"], reverse=True)
        if kind:
            records = [r for r in records
                       if r.get("_kind", "course") == kind]
        return [_snapshot(record) for record in records[:count]]


def cancel(job_id):
    """请求取消任务：成功发出取消返回 True，任务已结束（或不存在）返回 False。

    取消只是设一个 threading.Event；执行线程在每步之间（以及等待子进程的
    轮询循环里）检查它，一旦发现就 terminate 子进程并置 state=cancelled。

    ★ 返回 True 只表示**取消请求已受理**，不代表进程已经停了。
      真实停止发生在执行线程下次检查时（可能要等当前步骤退出）。
      想让界面准确反映这一点，请读 status()["cancelRequested"]
      与 state —— state 仍是 running 时就说明还在收尾。
    """
    with _LOCK:
        record = _JOBS.get(job_id)
        if record is None:
            return False
        if record["state"] in TERMINAL_STATES or record["state"] == STATE_INTERRUPTED:
            # interrupted 是"重启后已中断"的终态：没有执行线程在跑，
            # 受理取消只会让页面永远显示"正在取消…"。重试才是它该走的路。
            return False
        if record["_cancel"].is_set():
            return True                          # 已经请求过，重复调用无害
        record["_cancel"].set()
        record["message"] = "正在取消…"
        record["_updated"] = time.time()
        log_abs = record["_logAbs"]

    _append_log(log_abs, "收到取消请求，等当前步骤退出后终止")
    _persist()
    return True
