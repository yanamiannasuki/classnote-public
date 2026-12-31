#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""classnote Web UI —— 本地浏览 + 处理入口。

设计原则
--------
* **运行时零第三方依赖**：只用 Python 标准库，与项目第二环的取向一致。
  （开发/构建侧不算：`build_ppt.py` 要 python-pptx + Pillow，
   `make_icon.py` 要 Pillow，测试要 pytest —— 见 requirements-dev.txt）
* **本地 only**：只监听 127.0.0.1 / localhost；写接口要本地令牌。
  不是公网服务，也不打算是。
* **单文件前端**：index.html 自带 CSS/JS，无构建步骤。

★ 它会写文件（早期版本这里写的是"只读"，已经过时）
--------------------------------------------------
它**不是**只读的。用户明确点「处理新录音」/「上传」/「新建课程」时，会：

    .cache/uploads/          上传的音频副本
    .cache/audio/webui/      归一化后的派生音频（每个任务一个子目录）
    .cache/webui/            任务状态 jobs-state.json
    data/<课程>/notes/       生成的笔记（流水线产物）
    transcripts/<课程>/      转写稿
    audio/<课程>/            从收件箱归档的原始录音
    logs/webui-*.log         每个任务的日志
    prompts/courses/<id>.md  新建课程时复制的提示词模板
    courses.yaml             新建课程时追加一条（原子写 + 失败回滚）

    「浏览」路径（GET 接口）确实只读，不会改任何东西。

用法
----
    python server.py                # 自动识别项目根，默认 127.0.0.1:8765
    python server.py --port 9000
    python server.py --root D:\\path\\to\\classnote --open

接口
----
    GET  /                             前端页面（注入本次运行生成的令牌）
    GET  /api/courses                  课程与笔记清单
    GET  /api/note?course=&file=       单篇笔记（YAML 头 + 正文）
    GET  /api/jobs                     最近任务
    GET  /api/jobs/<id>                单个任务状态
    GET  /api/jobs/<id>/log            对应任务技术日志（最多返回末尾 512 KiB）
    GET  /api/jobs/<id>/export         下载任务结果 ZIP（不含原音频/日志）
    POST /api/process                  提交处理任务（要令牌）
    POST /api/upload                   上传音频（要令牌）
    POST /api/courses                  新建课程（要令牌）
    POST /api/jobs/<id>/cancel         取消任务（要令牌）
    POST /api/notes/trash              移入 30 天回收站（要令牌）
    POST /api/trash/<id>/restore       恢复回收站笔记（要令牌）
    POST /api/trash/<id>/delete        立即永久删除回收站项目（要令牌）

    写接口都要求 `X-Classnote-Token` 头 + `Host`/`Origin` 校验；
    JSON 接口还要求 `Content-Type: application/json`。
"""
import argparse
import datetime
import errno
import ipaddress
import io
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from portable_paths import source_dir

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# 默认项目根：本文件放在 <项目>/webui/ 下时，上一级就是项目根。
# ★ 光靠这一条不够：当前布局是 webui 与 classnote **平级**，上一级是工作区。
#   所以真正用的时候走 _detect_default_root()，按候选列表依次判断。
DEFAULT_ROOT = os.path.dirname(HERE)


def _looks_like_project_root(path):
    """判断一个目录是不是 classnote 项目根。

    ★ 为什么不能只看 `data/`：
      · **全新 clone 的公开仓库里没有 `data/`** —— 那是个人数据，被排除在外；
      · 第一次运行之前，`data/` 本来也不存在。
      旧逻辑只要 `data/` 不存在就返回 None，导致"刚 clone 下来裸跑 server.py
      直接报找不到项目根"，只能靠 `--root` 手动指定。

      所以判据改为「核心代码/配置是否齐全」为主，`data/` 只作为兜底加分项。
    """
    if not os.path.isdir(path):
        return False
    if (os.environ.get("CLASSNOTE_CODE_ROOT")
            and os.path.isfile(os.path.join(path, ".classnote-portable-root"))
            and os.path.isfile(os.path.join(source_dir(path), "summarize.py"))):
        return True
    markers = (
        os.path.join("src", "summarize.py"),        # 核心流水线
        os.path.join("src", "transcribe.py"),
        "courses.example.yaml",                     # 配置模板
        os.path.join("prompts", "base.md"),         # 提示词
    )
    if any(os.path.isfile(os.path.join(path, marker)) for marker in markers):
        return True
    # 兜底：老布局里可能只有 data/ 也已经算项目根
    return os.path.isdir(os.path.join(path, "data"))


def _detect_default_root():
    """在几种常见布局里找 classnote 项目根。

    支持的布局：
        <项目>/webui/server.py             → 上一级
        <工作区>/classnote-webui/server.py → 兄弟目录 classnote/（本项目采用）
        <仓库>/classnote-webui/server.py   → 兄弟目录 classnote/（整合仓库）
    找不到就返回 None，由调用方报错并要求显式传 --root ——
    绝不硬编码个人路径。
    """
    candidates = [
        os.path.dirname(HERE),                      # 集成到项目里：<项目>/webui/
        os.path.join(os.path.dirname(HERE), "classnote"),   # 兄弟目录
        os.path.join(os.path.dirname(HERE), "webui"),       # 反向：webui 在项目里
    ]
    seen = set()
    for path in candidates:
        path = os.path.abspath(path)
        if path in seen:
            continue
        seen.add(path)
        if _looks_like_project_root(path):
            return path
    return None

# ---- 安全相关的上限（见「本地 HTTP 服务的信任边界」）----
# JSON 请求体上限。接口只收几个短字段，64 KB 已经非常宽松。
MAX_JSON_BYTES = 64 * 1024
# 单个上传文件上限。两小时的 m4a 大约 100–200 MB，512 MB 留足余量。
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
# 上传流式写盘的分块大小：既不会把整个文件读进内存，也不会碎成太多小写。
UPLOAD_CHUNK = 256 * 1024

# 允许上传的音频扩展名
AUDIO_UPLOAD_EXTS = (".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg",
                     ".opus", ".mp4", ".amr")

# Windows 保留设备名：即使带扩展名也不能当文件名用（"aux.m4a" 会被系统劫持）
WINDOWS_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + ["COM%d" % i for i in range(1, 10)]
    + ["LPT%d" % i for i in range(1, 10)]
)

# 页面里注入 token 的占位符，由 _serve_index() 替换成真实值
TOKEN_PLACEHOLDER = "__CLASSNOTE_TOKEN__"

# 只允许绑定这两个本机地址。
# ★ 为什么在**代码里**硬限制，而不是只在 README 写"不建议"：
#   页面里会注入本地 token。若允许 `--host 0.0.0.0` 或局域网 IP，
#   同网段的任何机器都能打开页面、拿到 token，再调用写接口 ——
#   token 机制就完全白费了。要远程访问必须重新设计鉴权，本轮不做。
LOOPBACK_ONLY_HOSTS = ("127.0.0.1", "localhost")

_JOBS_MOD = None
_TRASH_LOCK = threading.RLock()
# 串行化笔记文件/顺序文件的写入（ThreadingHTTPServer 多线程；避免并发改乱）
_NOTES_WRITE_LOCK = threading.Lock()
TRASH_RETENTION_DAYS = 30
TRASH_SOURCE_EXTS = (".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg",
                     ".opus", ".amr", ".mp4")

# 课程笔记的手动显示顺序（覆盖默认的「讲次 → 类型 → 文件名」排序）。
# 放在 data/<课程>/.note-order.json：隐藏文件（Obsidian 会忽略），随 data 一起备份。
NOTE_ORDER_FILE = ".note-order.json"
NOTE_TITLE_MAX = 200


def _jobs():
    """惰性导入后台任务模块 jobs.py（缺这个文件时给出明确提示）。"""
    global _JOBS_MOD
    if _JOBS_MOD is not None:
        return _JOBS_MOD
    try:
        import jobs as _j                       # noqa: PLC0415
    except Exception as exc:                    # noqa: BLE001
        raise RuntimeError("后台任务模块 jobs.py 不可用：%s" % exc)
    _JOBS_MOD = _j
    return _JOBS_MOD


def _gpu_addon():
    """惰性导入 GPU 运行包模块 gpu_addon.py（缺这个文件时给出明确提示）。"""
    try:
        import gpu_addon as _g               # noqa: PLC0415
    except Exception as exc:                    # noqa: BLE001
        raise RuntimeError("GPU 运行包模块 gpu_addon.py 不可用：%s" % exc)
    return _g

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
}


# --------------------------------------------------------------------------
# 数据读取
# --------------------------------------------------------------------------

def read_frontmatter(text):
    """拆出 YAML 头（只处理本项目用到的 `键: 值` 和 `- 项` 形式）。

    返回 (meta: dict, body: str)。
    """
    meta = {}
    body = text
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            head = text[3:end]
            body = text[end + 4:]
            body = body.lstrip("\n")
            key = None
            for raw in head.splitlines():
                line = raw.rstrip()
                if not line.strip():
                    continue
                if line.lstrip().startswith("- ") and key:
                    # ★ 这里不能用 setdefault：如果 `来源:` 这一行先被解析成
                    #   空字符串（summarize.py 合并多段录音时写的正是
                    #   `来源:` + 换行 `  - 第1讲.txt` 这种格式），
                    #   键已存在 → setdefault 不会覆盖 → 列表项全部丢弃。
                    #   结果就是"多来源笔记的转写稿/音频永远关联不上"。
                    if not isinstance(meta.get(key), list):
                        meta[key] = []
                    meta[key].append(line.lstrip()[2:].strip().strip('"'))
                    continue
                if ":" in line:
                    k, v = line.split(":", 1)
                    k = k.strip()
                    v = v.strip().strip('"')
                    key = k
                    meta[k] = v
            # 把解析成列表的占位归一
            for k, v in list(meta.items()):
                if isinstance(v, list):
                    meta[k] = [x for x in v if x]
    return meta, body


def note_title(body, filename):
    """优先用一级标题，否则退回文件名。"""
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("# "):
            return line[2:].strip()
    return os.path.splitext(filename)[0]


# 中文数字 → 阿拉伯数字（够用到二十）
_CN_NUM = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _cn_to_int(s):
    """把「一」「十二」「二十」这类转成整数；认不出返回 None。"""
    s = s.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if s in _CN_NUM:
        return _CN_NUM[s]
    if s.startswith("十") and len(s) == 2 and s[1] in _CN_NUM:
        return 10 + _CN_NUM[s[1]]
    if len(s) == 2 and s[0] in _CN_NUM and s[1] == "十":
        return _CN_NUM[s[0]] * 10
    if len(s) == 3 and s[0] in _CN_NUM and s[1] == "十" and s[2] in _CN_NUM:
        return _CN_NUM[s[0]] * 10 + _CN_NUM[s[2]]
    return None


def lecture_number(meta, filename):
    """从 讲次 字段或文件名里取出讲次序号；非讲次类返回 None。

    认得的写法：讲次="第一次" / "第三讲"；文件名里的「第N次」「第N讲」「第3讲」。
    """
    cn = r"[0-9]+|[一二三四五六七八九十]{1,3}"

    # 1) 讲次字段优先（最可靠）
    src = (meta.get("讲次") or "").strip()
    if src:
        m = re.search(r"第\s*(" + cn + r")\s*[次讲課课]", src)
        if m:
            n = _cn_to_int(m.group(1))
            if n:
                return n
        m = re.search(r"^(" + cn + r")$", src)
        if m:
            n = _cn_to_int(m.group(1))
            if n:
                return n

    # 2) 文件名里找「第N次 / 第N讲」
    m = re.search(r"第\s*(" + cn + r")\s*[次讲課课]", filename)
    if m:
        n = _cn_to_int(m.group(1))
        if n:
            return n

    # 3) 文件名里找裸数字（如 第3讲 / 示例课5_norm）
    m = re.search(r"(?<![\d])(\d{1,2})(?=[_\-\s.]|$)", filename)
    if m:
        n = int(m.group(1))
        if 1 <= n <= 40:
            return n

    return None


# 同讲次内排序：课堂笔记在前，汇报分析居中，汇总结论在后
_KIND_ORDER = {"课堂笔记": 0, "小组汇报分析": 1, "考试重点汇总": 2}


def sort_key(note):
    n = lecture_number(note.get("meta") or {}, note["file"])
    kind = _KIND_ORDER.get(note.get("kind") or "", 3)
    return (0 if n else 1, n or 0, kind, note["file"])


# ---------------------------------------------------------------------------
# 笔记的手动显示顺序（data/<课程>/.note-order.json）
# ---------------------------------------------------------------------------
# 默认顺序由 sort_key 按「讲次 → 类型 → 文件名」决定；但上传顺序错乱、AI 判错
# 讲次、或用户就是想按自己的习惯排时，需要一个显式顺序覆盖。顺序只存文件名，
# 不碰笔记内容；新笔记（不在顺序文件里）按默认排序追加到末尾。

def _note_order_path(course_dir):
    return os.path.join(course_dir, NOTE_ORDER_FILE)


def read_note_order(course_dir):
    """读手动顺序；文件不存在 / 损坏 / 含非法条目 / 经过链接时一律忽略（回退默认排序）。"""
    if _is_reparse_point(course_dir):
        return []
    path = _note_order_path(course_dir)
    if _is_reparse_point(path):
        return []
    try:
        with io.open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return []
    order = data.get("order") if isinstance(data, dict) else None
    if not isinstance(order, list):
        return []
    out = []
    for fn in order:
        if (isinstance(fn, str) and fn.endswith(".md") and not fn.startswith(".")
                and "/" not in fn and "\\" not in fn and ".." not in fn
                and ":" not in fn and fn not in out):
            out.append(fn)
    return out


def _apply_note_order(notes, order):
    """按手动顺序重排；列表里没有的新笔记保持默认顺序追加在后面。"""
    if not order:
        return notes
    by_file = {n["file"]: n for n in notes}
    ordered = [by_file[fn] for fn in order if fn in by_file]
    seen = {n["file"] for n in ordered}
    ordered.extend(n for n in notes if n["file"] not in seen)
    return ordered


def _write_note_order(course_dir, files):
    """原子写顺序文件（临时文件 + os.replace）。

    路径经过符号链接 / NTFS Junction 时拒绝（含已有顺序文件被换成链接的情况），
    避免把顺序写到项目外或覆盖链接目标。
    """
    if _is_reparse_point(course_dir):
        raise ValueError("路径包含符号链接或目录联接，已拒绝")
    path = _note_order_path(course_dir)
    if _is_reparse_point(path):
        raise ValueError("路径包含符号链接或目录联接，已拒绝")
    fd, tmp = tempfile.mkstemp(prefix=".note-order-", suffix=".tmp", dir=course_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"order": files,
                       "updatedAt": datetime.datetime.now().isoformat(timespec="seconds")},
                      fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        if _is_reparse_point(path):
            raise ValueError("路径包含符号链接或目录联接，已拒绝")
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _default_sort_key_for_file(notes_dir, filename):
    """单个文件按默认规则算排序键（保存顺序时给"未列出的新笔记"定位用）。"""
    try:
        with io.open(os.path.join(notes_dir, filename), encoding="utf-8") as fh:
            meta, _body = read_frontmatter(fh.read())
    except OSError:
        return (1, 0, 3, filename)
    return sort_key({"file": filename, "meta": meta,
                     "kind": meta.get("类型") or "课堂笔记"})


def reorder_notes(root, course, files):
    """保存课程笔记的手动显示顺序，返回最终保存的完整顺序。

    `files` 必须是该课程 notes/ 下真实存在的 .md 文件名（可只给一部分：
    未列出的笔记按默认排序追加到末尾 —— 兼容"排序期间后台又生成了新笔记"）。
    任何未知/非法文件名都整体拒绝，不写半截。
    ★ 课程名/文件名走与 `_note_path` 相同的严格校验；课程目录、notes 目录、
      顺序文件路径上任何一层是符号链接 / NTFS Junction 都拒绝。
    """
    _validate_note_course(course)
    if not isinstance(files, list):
        raise ValueError("笔记顺序必须是文件名列表")
    if len(files) > 2000:
        raise ValueError("笔记数量过多")
    root_abs = os.path.abspath(str(root))
    course_dir = os.path.join(root_abs, "data", course)
    notes_dir = os.path.join(course_dir, "notes")
    order_path = _note_order_path(course_dir)
    if (_has_reparse_in_path(root_abs, notes_dir)
            or _has_reparse_in_path(root_abs, order_path)):
        raise ValueError("路径包含符号链接或目录联接，已拒绝")
    if not os.path.isdir(notes_dir):
        raise FileNotFoundError(course)
    current = []
    for fn in sorted(os.listdir(notes_dir)):
        # 与 list_courses / read_note 同一套名校验：列出来的笔记才参与排序，
        # 避免一条超长/隐藏名把整单 reorder 拒掉
        try:
            _validate_note_filename(fn)
        except ValueError:
            continue
        path = os.path.join(notes_dir, fn)
        if _is_reparse_point(path) or not os.path.isfile(path):
            continue
        current.append(fn)
    current_set = set(current)
    order = []
    for fn in files:
        _validate_note_filename(fn)
        if fn not in current_set:
            raise ValueError("笔记不存在：%s" % fn)
        if fn not in order:
            order.append(fn)
    missing = [fn for fn in current if fn not in order]
    missing.sort(key=lambda fn: _default_sort_key_for_file(notes_dir, fn))
    order.extend(missing)
    with _NOTES_WRITE_LOCK:
        _write_note_order(course_dir, order)
    return order


def strip_leading_h1(body, title):
    """正文里的第一个 H1 已经拿去做页面标题了，去掉以免重复。"""
    lines = body.splitlines()
    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        if line.strip() == "# " + title:
            return "\n".join(lines[idx + 1:]).lstrip("\n")
        break
    return body


def load_course_index(root):
    """读 courses.yaml，建立 data_dir(中文目录名) → {id, name} 的映射。"""
    index = {}
    yaml_path = os.path.join(root, "courses.yaml")
    if not os.path.isfile(yaml_path):
        return index
    try:
        sys.path.insert(0, source_dir(root))
        import summarize as _s          # noqa: PLC0415
        _defaults, courses = _s.parse_courses_yaml(yaml_path)
        for c in courses:
            cid = c.get("id")
            if not cid:
                continue
            ddir = c.get("data_dir") or cid
            index[ddir] = {"id": cid, "name": c.get("name") or ddir}
    except Exception:                    # noqa: BLE001
        return index
    return index


def _listable_course_name(name):
    """课程目录名能否作为课程列出（与笔记读取用同一套名校验，隐藏名不算）。"""
    if not isinstance(name, str) or name.startswith("."):
        return False
    try:
        _validate_note_course(name)
    except ValueError:
        return False
    return True


def list_courses(root):
    """扫描 data/<课程>/notes/*.md。"""
    data_dir = os.path.join(root, "data")
    courses = []
    if not os.path.isdir(data_dir):
        return courses
    # data/ 本身是符号链接 / Junction：不沿它去列项目外目录（与笔记读取的拒绝口径一致）
    if _has_reparse_in_path(root, data_dir):
        return courses
    index = load_course_index(root)

    # ★ 跳过隐藏目录（例如 Obsidian 在 data/ 下生成的 `.obsidian`）、
    #   名字非法的目录、以及符号链接 / NTFS Junction 指向的目录。
    #   这些都不是正常课程；之前会被当成课程显示在左栏，点进去什么也没有。
    folders = {name for name in os.listdir(data_dir)
               if _listable_course_name(name)
               and os.path.isdir(os.path.join(data_dir, name))
               and not _is_reparse_point(os.path.join(data_dir, name))}
    folders.update(name for name in index.keys()
                   if _listable_course_name(name)
                   and not _is_reparse_point(os.path.join(data_dir, name)))
    for name in sorted(folders):
        cdir = os.path.join(data_dir, name)
        notes_dir = os.path.join(cdir, "notes")
        readable_notes = os.path.isdir(notes_dir) and not _is_reparse_point(notes_dir)
        notes = []
        for fn in sorted(os.listdir(notes_dir)) if readable_notes else []:
            # 与 read_note / rename / reorder 同一套名校验：列出来的笔记必须读得到、
            # 改得了、排得动（隐藏名 / 超长名（>240）/ 含 `..` 等不再列出，也不再拖累排序）
            try:
                _validate_note_filename(fn)
            except ValueError:
                continue
            path = os.path.join(notes_dir, fn)
            if _is_reparse_point(path):
                continue
            try:
                stat = os.stat(path)
            except OSError:
                continue
            try:
                with io.open(path, encoding="utf-8") as fh:
                    text = fh.read()
            except OSError:
                continue
            meta, body = read_frontmatter(text)
            notes.append({
                "file": fn,
                "title": note_title(body, fn),
                "lecture": meta.get("讲次") or "",
                "lectureNo": lecture_number(meta, fn),
                "kind": meta.get("类型") or "课堂笔记",
                "audioLen": meta.get("音频时长") or "",
                "transcribeTime": meta.get("转写耗时") or "",
                "bytes": stat.st_size,
                "mtime": int(stat.st_mtime),
                "meta": meta,
            })
        notes.sort(key=sort_key)
        # 用户手动调整过的顺序优先（没有顺序文件 / 新笔记则保持默认排序追加在末尾）
        notes = _apply_note_order(notes, read_note_order(cdir))
        info = index.get(name, {})
        courses.append({
            "name": name,
            "id": info.get("id", ""),
            "notes": notes,
        })
    return courses


# =====================================================================
# courses.yaml 的写入：全量校验 → 原子写 → 有限回滚
# =====================================================================

# 串行化配置写入：ThreadingHTTPServer 是多线程的，两个请求同时改配置会损坏文件
_COURSES_WRITE_LOCK = threading.Lock()


def validate_data_dir(value):
    """校验并规范化数据目录名。

    ★ 比"不能含路径分隔符"严格得多。这里额外拒绝：
      `.` / `..`（会跳出项目目录）、控制字符、Windows 保留设备名
      （`aux`、`con` 之类的目录名在 Windows 上会出各种怪问题）、
      末尾的点和空格（Windows 会静默去掉，导致路径和预期不一致）。
    """
    v = (value or "").strip()
    if not v:
        raise ValueError("数据目录名不能为空")
    if len(v) > 40:
        raise ValueError("数据目录名最多 40 个字符")
    if v in (".", ".."):
        raise ValueError("数据目录名不能是 . 或 ..")
    if any(ord(c) < 32 or ord(c) == 127 for c in v):
        raise ValueError("数据目录名不能含控制字符")
    if re.search(r'[\\/:*?"<>|]', v):
        raise ValueError("数据目录名不能含路径分隔符或 Windows 非法字符")
    if v.endswith(".") or v.endswith(" "):
        raise ValueError("数据目录名不能以点或空格结尾")
    if v.split(".")[0].upper() in WINDOWS_RESERVED_NAMES:
        raise ValueError("数据目录名不能是 Windows 保留名：%s" % v)
    return v


def yaml_scalar(value):
    """把字符串安全地写成单行 YAML 标量。

    ★ 为什么不能直接拼：项目用的是自己的极简解析器
      （`summarize._parse_value`）：带引号的值取到闭合引号为止、**不做转义**；
      裸值会在「空白 + #」处被当成行尾注释切掉。
      所以这里只输出**能保证 round-trip** 的形式：
        · 普通值 → 裸写
        · 含特殊字符 → 加引号（单双引号只能出现一种）
        · 含控制字符 / 同时含两种引号 → 直接拒绝，绝不写出会损坏的配置
    """
    v = str(value)
    if any(ord(c) < 32 or ord(c) == 127 for c in v):
        raise ValueError("取值不能含换行或控制字符")
    if '"' in v and "'" in v:
        raise ValueError("取值不能同时包含单引号和双引号（无法安全写入 YAML）")

    needs_quote = (
        v == ""
        or v != v.strip()
        or v.endswith(":")
        or ": " in v
        or " #" in v
        or "#" in v
        or v.startswith(tuple("[]{}&*!|>%@`\"'-,?:"))
        or v.lower() in ("null", "~", "true", "false", "yes", "no", "on", "off")
        or re.match(r"^-?\d+(\.\d+)?$", v)
    )
    if not needs_quote:
        return v
    if '"' not in v:
        return '"' + v + '"'
    return "'" + v + "'"


def atomic_write_text(path, text, retries=None, delay=None):
    """先写临时文件、fsync，再 `os.replace`。**瞬时失败会退避重试**。

    中途崩溃只会留下一个临时文件，**不会留下半个配置文件** ——
    这一点对本项目很关键：courses.yaml 损坏等于所有课程都读不出来。

    ★ 为什么要重试：Windows 上 `os.replace` 也可能瞬时失败 ——
      杀毒软件正在扫描刚写出的临时文件、索引器持有目标文件句柄，
      都会抛 WinError 32 / 5，通常几十毫秒就释放。
      不重试的话，一次偶发占用就会让"新建课程"整体失败，用户完全无法理解。
    """
    tries = ATOMIC_WRITE_RETRIES if retries is None else retries
    wait = ATOMIC_WRITE_RETRY_DELAY if delay is None else delay

    last_error = None
    for attempt in range(1, tries + 1):
        try:
            _atomic_write_text_once(path, text)
            return
        except OSError as exc:
            last_error = exc
            if attempt < tries:
                time.sleep(wait * attempt)
    raise last_error


def _atomic_write_text_once(path, text):
    """原子写一次（不重试）。"""
    folder = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".courses-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# 原子写的重试参数（与回滚同一套思路，见 rollback_created 的注释）
ATOMIC_WRITE_RETRIES = 8
ATOMIC_WRITE_RETRY_DELAY = 0.05


# 回滚时的重试参数。
# ★ 为什么必须重试：Windows 上删除文件/目录可能**瞬时**失败 ——
#   杀毒软件正在扫描、资源管理器/索引器刚打开过、系统还在收尾上一次删除，
#   都会让 os.unlink / os.rmdir 抛 WinError 32（共享冲突）或 WinError 5（拒绝访问）。
#   这些锁通常在几十毫秒内释放，但**一次都不重试**就会让回滚静默放弃，
#   留下半成品目录/文件。慢磁盘 + 实时杀毒的环境下这是**稳定复现**的，
#   快机器上只是碰巧躲过 —— 典型的"我这儿过、你那儿红"。
ROLLBACK_RETRIES = 8
ROLLBACK_RETRY_DELAY = 0.05        # 秒；第 n 次失败后等 n * 0.05 秒，总预算约 1.8 秒


def _rollback_step(kind, path, expected):
    """尝试回滚一项。返回 True 表示"这项已经处理完（删了或确认不该删）"。

    抛 OSError 表示**这次没成功**，调用方会稍后重试。
    """
    if kind == "dir":
        if not os.path.isdir(path):
            return True
        if os.listdir(path):
            # 里面还有东西 → 说明并非（或已不再是）我们刚建的空目录，
            # 宁可留着也不能删用户的东西
            return True
        os.rmdir(path)
        return True

    if kind == "file":
        if not os.path.isfile(path):
            return True
        # ★ Windows 上不能删除仍被打开的文件（WinError 32）：
        #   先读完、退出 with 关闭句柄，再删
        with io.open(path, encoding="utf-8") as fh:
            unchanged = expected is not None and fh.read() == expected
        if not unchanged:
            # 内容已被人改过 → 不是我们的东西了，保留
            return True
        os.unlink(path)
        return True

    return True


def rollback_created(created, retries=None, delay=None):
    """回滚**本次操作新建**的内容，返回没能清掉的残留列表。

    ★ 安全原则（任务书第 1.6 条）：绝不能删除用户已有目录或文件。
      所以每一步都先确认"这是我们刚建的、而且没被人动过"：
        · 目录 → 必须为空才删
        · 文件 → 内容必须与我们刚写入的完全一致才删
      任何一项对不上就跳过（宁可留垃圾，也不误删用户数据）。

    ★ 健壮性：瞬时失败（Windows 共享冲突 / 拒绝访问）会**退避重试**，
      而不是一次失败就永远放弃。详见 ROLLBACK_RETRIES 的注释。

    返回：[(kind, path, exc), ...] —— 重试耗尽后仍然没清掉的项。
          （调用方负责把这件事说出去；静默失败正是上一次踩的坑。）
    """
    tries = ROLLBACK_RETRIES if retries is None else retries
    wait = ROLLBACK_RETRY_DELAY if delay is None else delay

    leftovers = []
    for kind, path, expected in reversed(created):
        last_error = None
        for attempt in range(1, tries + 1):
            try:
                _rollback_step(kind, path, expected)
                last_error = None
                break
            except OSError as exc:
                last_error = exc
                if attempt < tries:
                    time.sleep(wait * attempt)
        if last_error is not None:
            leftovers.append((kind, path, last_error))
    return leftovers


def _remove_quietly(path, retries=3, delay=0.02):
    """尽力删除一个临时文件：失败重试几次；仍失败就写 stderr 提醒（不静默留垃圾）。"""
    for attempt in range(1, retries + 1):
        try:
            os.unlink(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt < retries:
                time.sleep(delay * attempt)
    try:
        sys.stderr.write("  ⚠️ 临时文件清理失败（可手动删除）：%s\n" % path)
    except Exception:                       # noqa: BLE001
        pass
    return False


def _publish_prompt_file(prompt_abs, prompt_rel, prompt_body):
    """把课程提示词写入同目录临时文件，再**原子且不覆盖**地发布；失败清理临时文件。

    ★ 旧写法直接 `open(prompt_abs, "w")`：写到一半失败（磁盘满 / 权限 / 杀软占用）会在
      prompts/courses/ 留下一截残片；它当时还没进回滚清单，回滚不会删，重试又被
      「提示词文件已存在」挡住 —— 课程建不出来还得手工清理。
    ★ 发布不用 `os.replace`（它会覆盖目标）：Windows 用 `os.rename`（目标存在时原子报
      FileExistsError、保留目标），其它平台用 `os.link`（原子的"仅当不存在时创建"）再删
      临时名。这样「检查后、发布前被别人放了同名文件」的竞态也不会覆盖用户文件
      （2026-12-22 审查修复）。
    ★ 发布遇到瞬时占用（杀软/索引器）与 `atomic_write_text` 一样退避重试；
      fsync 失败**不吞**（与 `atomic_write_text` 口径一致），交给回滚。
    """
    folder = os.path.dirname(prompt_abs)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".prompt-", suffix=".tmp", dir=folder)
    try:
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        except BaseException:
            # fdopen 失败时 fd 还没被接管：显式关掉，避免句柄泄漏
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with fh:
            fh.write(prompt_body)
            fh.flush()
            os.fsync(fh.fileno())
        # 资源检查之后可能有外部改动：先快速确认一次（真正的"不覆盖"由原子发布保证）
        if os.path.lexists(prompt_abs):
            raise ValueError("提示词文件已存在：%s" % prompt_rel)
        last_error = None
        for attempt in range(1, ATOMIC_WRITE_RETRIES + 1):
            try:
                if os.name == "nt":
                    # Windows：目标已存在时 os.rename 原子失败（FileExistsError / 183）
                    os.rename(tmp, prompt_abs)
                    tmp = None
                else:
                    try:
                        os.link(tmp, prompt_abs)
                    except FileExistsError:
                        raise
                    except OSError as link_exc:
                        # 只有「文件系统不支持硬链接」才回退；其它 OSError（占用/权限/IO）
                        # 交给外层重试，不能直接 replace（会绕过重试且重新引入覆盖窗口）
                        unsupported = (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS,
                                       getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
                                       errno.EXDEV)
                        if link_exc.errno not in unsupported:
                            raise
                        # 文件系统不支持硬链接（如 FAT/exFAT）：退回"再查 + replace"（尽力而为）
                        if os.path.lexists(prompt_abs):
                            raise FileExistsError(prompt_abs)
                        os.replace(tmp, prompt_abs)
                        tmp = None
                    else:
                        _remove_quietly(tmp)
                        tmp = None
                last_error = None
                break
            except FileExistsError:
                raise ValueError("提示词文件已存在：%s" % prompt_rel)
            except OSError as exc:
                last_error = exc
                if os.path.lexists(prompt_abs):
                    raise ValueError("提示词文件已存在：%s" % prompt_rel)
                if attempt < ATOMIC_WRITE_RETRIES:
                    time.sleep(ATOMIC_WRITE_RETRY_DELAY * attempt)
        if last_error is not None:
            raise last_error
    finally:
        if tmp and os.path.exists(tmp):
            _remove_quietly(tmp)


def add_course(root, course_id, name, data_dir, language="zh", category="school"):
    """登记一门新课程：校验 → 建目录 → 建提示词 → 原子写 courses.yaml。

    只做「新建」：已存在的 id / 已被占用的数据目录一律报错，绝不覆盖任何东西。
    写入失败时只回滚本次新建且仍为空/未被改动的内容。
    """
    course_id = (course_id or "").strip()
    name = (name or "").strip()
    language = (language or "zh").strip()
    category = (category or "school").strip()

    # ---- 1) 全部输入校验（在任何写操作之前完成）----
    if not re.match(r"^[a-z][a-z0-9-]{1,30}$", course_id):
        raise ValueError("课程 id 只能用小写字母、数字、连字符，且以字母开头（2–31 位）")
    if not name:
        raise ValueError("课程名不能为空")
    if len(name) > 40:
        raise ValueError("课程名最多 40 个字符")
    data_dir = validate_data_dir(data_dir or name or course_id)
    if language not in ("zh", "auto", "en", "ja", "ko"):
        raise ValueError("语言只支持 zh / auto / en / ja / ko")
    if category not in ("school", "outside"):
        raise ValueError("分类只支持 school（校内）/ outside（校外）")

    yaml_path = os.path.join(root, "courses.yaml")
    if not os.path.isfile(yaml_path):
        raise ValueError("找不到 courses.yaml")

    prompt_rel = "prompts/courses/%s.md" % course_id
    prompt_abs = os.path.join(root, prompt_rel)
    template_abs = os.path.join(root, "prompts", "courses", "_template.md")

    sub_dirs = [
        os.path.join("data", data_dir, "notes"),
        os.path.join("transcripts", data_dir),
        os.path.join("audio", data_dir),
    ]

    # ---- 2) 资源检查：id / 数据目录 / 已有内容 ----
    # 加锁：读-判断-写 必须是一个整体，否则两个并发请求可能都通过检查
    with _COURSES_WRITE_LOCK:
        _defaults, courses = _parse_courses(root)

        if course_id in {c.get("id") for c in courses}:
            raise ValueError("课程 id 已存在：%s" % course_id)
        if os.path.isfile(prompt_abs):
            raise ValueError("提示词文件已存在：%s" % prompt_rel)

        for c in courses:
            other = (c.get("data_dir") or c.get("id") or "").strip()
            if other == data_dir:
                raise ValueError(
                    "数据目录「%s」已被课程 %s 使用，不能复用（会混在一起）"
                    % (data_dir, c.get("id")))
        for sub in sub_dirs:
            abs_sub = os.path.join(root, sub)
            if os.path.isdir(abs_sub) and os.listdir(abs_sub):
                raise ValueError("目录已存在且不为空：%s（请换个数据目录名）" % sub)

        # ★ 写入前检查路径各层：data / transcripts / audio / prompts 任何一层被换成
        #   符号链接或 NTFS Junction 时拒绝（否则会在项目外建目录、写提示词；
        #   与笔记读写同一口径）。
        for sub in sub_dirs:
            if _has_reparse_in_path(root, os.path.join(root, sub)):
                raise ValueError("目录路径经过符号链接或目录联接，已拒绝：%s" % sub)
        if _has_reparse_in_path(root, prompt_abs):
            raise ValueError("提示词路径经过符号链接或目录联接，已拒绝：%s" % prompt_rel)

        # ---- 3) 开始写：记录每一步新建了什么，失败时按记录回滚 ----
        created = []
        try:
            for sub in sub_dirs:
                abs_sub = os.path.join(root, sub)

                # 先记下这次**真正会新建**的每一层目录，回滚时才能逐层清掉。
                # 只记最内层是不够的：`data/<课>/notes` 被删掉后，
                # 上一层的 `data/<课>` 仍然是本次新建的空壳，会留下来。
                new_levels = []
                probe = abs_sub
                while not os.path.isdir(probe):
                    new_levels.append(probe)
                    parent = os.path.dirname(probe)
                    if parent == probe:
                        break
                    probe = parent

                try:
                    os.makedirs(abs_sub, exist_ok=True)
                finally:
                    # ★ 即使 makedirs 中途失败（外层建好、内层失败），也要把**已经建出来的**
                    #   层记进回滚清单；旧写法只在成功后 append，失败时会留下 data/<课> 空壳。
                    for level in reversed(new_levels):      # 由外到内
                        if os.path.isdir(level):
                            created.append(("dir", level, None))

            prompt_body = None
            if os.path.isfile(template_abs):
                with io.open(template_abs, encoding="utf-8") as fh:
                    prompt_body = fh.read().replace("<在这里填课程名>", name)
                # ★ 先写临时文件再原子发布：写到一半失败不会留下半截提示词
                #   （旧写法失败后重试会被"提示词文件已存在"挡住）
                _publish_prompt_file(prompt_abs, prompt_rel, prompt_body)
                created.append(("file", prompt_abs, prompt_body))

            # ---- 4) 生成并**验证**新配置，再原子替换 ----
            with io.open(yaml_path, encoding="utf-8") as fh:
                old_text = fh.read()

            entry = (
                "  - id: %s\n"
                "    data_dir: %s\n"
                "    name: %s\n"
                "    category: %s\n"
                "    prompt: %s\n"
                "    language: %s\n"
                "\n"
            ) % (
                yaml_scalar(course_id),
                yaml_scalar(data_dir),
                yaml_scalar(name),
                yaml_scalar(category),
                yaml_scalar(prompt_rel),
                yaml_scalar(language),
            )

            marker = "  # ============ 校外 / 课外班课程 ============"
            if category == "school" and marker in old_text:
                new_text = old_text.replace(marker, entry + marker, 1)
            else:
                new_text = old_text.rstrip("\n") + "\n\n" + entry

            # 替换前先在一个临时文件上验证：新配置必须能被解析器读出来，
            # 且新课程字段完全等于我们想写的值。验证不过就中止。
            _verify_new_config(root, new_text, course_id, {
                "id": course_id, "data_dir": data_dir, "name": name,
                "category": category, "prompt": prompt_rel,
                "language": language,
            })

            atomic_write_text(yaml_path, new_text)

        except BaseException as exc:
            # 回滚：重试耗尽后仍清不掉的，要**说出来**，不能静默吞掉
            leftovers = rollback_created(created)
            if leftovers:
                detail = "；".join(
                    "%s（%s）" % (os.path.basename(path), err)
                    for _kind, path, err in leftovers)
                message = ("新建课程失败，且回滚未能清理干净：%s。"
                           "这些是本次操作新建的残留，可手动删除。" % detail)
                try:
                    sys.stderr.write("  ⚠️ %s\n" % message)
                except Exception:                   # noqa: BLE001
                    pass
                try:
                    exc.add_note(message)           # 让 traceback 里也带这条信息
                except Exception:                   # noqa: BLE001
                    pass
            raise

    return {"id": course_id, "name": name, "dataDir": data_dir,
            "language": language, "category": category,
            "created": [c[1].replace(root + os.sep, "") for c in created]}


def _verify_new_config(root, text, course_id, expected):
    """在真正替换前，用项目解析器验证新配置：能解析、能读回、字段一致。"""
    probe = os.path.join(root, ".courses-verify.tmp")
    with io.open(probe, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    try:
        defaults, courses = _parse_courses_file(probe)
    finally:
        try:
            os.unlink(probe)
        except OSError:
            pass

    found = None
    for c in courses:
        if c.get("id") == course_id:
            found = c
            break
    if found is None:
        raise ValueError("内部错误：新配置没有解析出刚添加的课程（已中止，原配置未改动）")
    for key, want in expected.items():
        got = found.get(key)
        if got != want:
            raise ValueError(
                "内部错误：字段 %s 写入后读回是 %r，期望 %r（已中止，原配置未改动）"
                % (key, got, want))


def _parse_courses_file(yaml_path):
    """解析任意路径的 courses 配置；解析器不可用时返回空。

    解析器（summarize）放在 `<root>/src` 下，
    而配置文件就在 root 里，所以 dirname(yaml_path) 就是项目根。
    """
    if not os.path.isfile(yaml_path):
        return {}, []
    src = os.path.join(os.path.dirname(os.path.abspath(yaml_path)), "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import summarize as _s          # noqa: PLC0415
    return _s.parse_courses_yaml(yaml_path)


def _parse_courses(root):
    """解析 `<root>/courses.yaml`；文件缺失时返回空。"""
    return _parse_courses_file(os.path.join(root, "courses.yaml"))


def _replace_default_device(text, device):
    """在 courses.yaml 文本中只改 defaults.device，保留注释和课程列表。"""
    lines = text.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        if not re.match(r"^defaults\s*:\s*(#.*)?$", line.rstrip("\r\n")):
            continue
        eol = "\r\n" if line.endswith("\r\n") else "\n"
        for j in range(idx + 1, len(lines)):
            cur = lines[j]
            stripped = cur.strip()
            if stripped and not cur.startswith((" ", "\t")):
                break
            m = re.match(r"^(\s*device\s*:\s*)([^\s#]+)(.*)$", cur.rstrip("\r\n"))
            if m:
                cur_eol = "\r\n" if cur.endswith("\r\n") else "\n"
                lines[j] = m.group(1) + device + m.group(3) + cur_eol
                return "".join(lines)
        lines.insert(idx + 1, "  device: " + device + eol)
        return "".join(lines)
    prefix = "defaults:\n  device: " + device + "\n\n"
    return prefix + text


def set_default_device(root, device):
    """校验并持久切换 courses.yaml 的 defaults.device，返回生效设备与精度。"""
    device, compute = _jobs().validate_device_choice(root, device)
    yaml_path = os.path.join(root, "courses.yaml")
    with _COURSES_WRITE_LOCK:
        if os.path.isfile(yaml_path):
            with io.open(yaml_path, encoding="utf-8") as fh:
                old_text = fh.read()
        else:
            old_text = ""
        new_text = _replace_default_device(old_text, device)
        if new_text != old_text:
            old_defaults, old_courses = _parse_courses(root)
            probe = os.path.join(root, ".courses-verify.tmp")
            with io.open(probe, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(new_text)
            try:
                new_defaults, new_courses = _parse_courses_file(probe)
            finally:
                try:
                    os.unlink(probe)
                except OSError:
                    pass
            if (str(new_defaults.get("device") or "").strip().lower() != device
                    or [c.get("id") for c in new_courses] != [c.get("id") for c in old_courses]):
                raise ValueError("写入设备配置后校验失败，原 courses.yaml 未改动")
            atomic_write_text(yaml_path, new_text)
    return {"device": device, "computeType": compute}


# ---------------------------------------------------------------------------
# 路径安全：重解析点（符号链接 / NTFS Junction）+ 笔记名片段校验
# ---------------------------------------------------------------------------
# Windows 重解析点里只有 "name surrogate" 位（0x20000000）表示"指向另一个路径"：
#   symlink 0xA000000C、junction / mount point 0xA0000003 …
# ★ 不能按 FILE_ATTRIBUTE_REPARSE_POINT(0x400) 一刀切：OneDrive / Cloud Files 的占位
#   文件与目录（IO_REPARSE_TAG_CLOUD 0x9000001A 等）也带 0x400，但它们不是链接；
#   项目放在 OneDrive（Files On-Demand 默认开启）时会把整个 data/ 误判成链接、
#   课程/笔记全部消失（2026-12-22 审查发现）。
_NAME_SURROGATE_BIT = 0x20000000

# 不能出现在课程目录名 / 笔记文件名里的字符（Windows 非法字符 + 路径分隔符 + 冒号）
_NOTE_NAME_BAD = set('/\\:*?"<>|')


def _is_reparse_point(path):
    """路径本身是否是符号链接 / NTFS Junction（指向另一个路径的重解析点）。

    ★ Windows 上目录联接（`mklink /J`，普通用户可建）在 `os.path.islink()` 下
      返回 False，但 `os.path.realpath()` 会跟进去 —— 只查 islink 挡不住。
    ★ 只认 name-surrogate 位：OneDrive / 云占位符不算链接（见 _NAME_SURROGATE_BIT 注释）。
      （jobs.py 里有同名实现；两模块各自独立，避免 server → jobs 的导入耦合。）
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

    不检查 root 本身（项目根是启动参数，属于信任起点）；检查它下面的
    data、data/<课程>、notes、目标文件。path 不在 root 下（`..` 逃逸/跨盘）也返回 True。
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


def _validate_note_course(course):
    """课程目录名校验：必须是纯目录名。

    ★ 旧实现只拦 `/ \\ ..` —— 在 Windows 上 `C:foo` 这种「驱动器相对路径」会让
      `os.path.join(root, "data", "C:foo", ...)` 直接变成 `C:foo\\...`，脱离项目目录。
      这里拒绝驱动器前缀、冒号、路径分隔符、Windows 非法字符、控制字符、
      首尾点/空格与 `.`/`..`。正常中文课程名（如「安全教育」）不受影响。
    """
    if not isinstance(course, str):
        raise ValueError("参数无效")
    if not course:
        raise ValueError("缺少参数")
    if len(course) > 80:
        raise ValueError("非法课程名")
    if os.path.splitdrive(course)[0]:
        raise ValueError("非法课程名")
    if any(ch in _NOTE_NAME_BAD for ch in course) or any(ord(ch) < 32 or ord(ch) == 127 for ch in course):
        raise ValueError("非法课程名")
    if course in (".", "..") or course.startswith(".") or course.endswith(".") or course.endswith(" "):
        raise ValueError("非法课程名")
    return course


def _validate_note_filename(filename):
    """笔记文件名校验：纯文件名 + `.md`，拒绝驱动器/分隔符/冒号/控制字符/`..`/隐藏名。"""
    if not isinstance(filename, str):
        raise ValueError("参数无效")
    if not filename:
        raise ValueError("缺少参数")
    if len(filename) > 240:
        raise ValueError("非法文件名")
    if os.path.splitdrive(filename)[0]:
        raise ValueError("非法文件名")
    if any(ch in _NOTE_NAME_BAD for ch in filename) or any(ord(ch) < 32 or ord(ch) == 127 for ch in filename):
        raise ValueError("非法文件名")
    if filename.startswith(".") or ".." in filename or filename in (".", ".."):
        raise ValueError("非法文件名")
    if os.path.basename(filename) != filename:
        raise ValueError("非法文件名")
    if not filename.endswith(".md"):
        raise ValueError("只支持 .md")
    return filename


def _note_path(root, course, filename):
    """安全校验并拼出 `data/<course>/notes/<file>.md` 路径（不检查存在）。

    ★ 四道校验缺一不可：
      1. 课程名 / 文件名都是纯名字（无驱动器、冒号、分隔符、`..`、控制字符、隐藏名）；
      2. 拼出来的路径（root 之下每一层）都不是符号链接 / NTFS Junction；
      3. realpath 后仍位于 `<root>/data/<course>/notes` 里
         （防驱动器相对路径 `C:foo.md`、绝对路径、父目录穿越等 join 后跑出预期目录）；
      4. 最终返回的仍是原始拼出的路径（绝不接受重定向后的路径）。
    """
    if not isinstance(course, str) or not isinstance(filename, str):
        raise ValueError("参数无效")
    _validate_note_course(course)
    _validate_note_filename(filename)
    root_abs = os.path.abspath(str(root))
    notes_dir = os.path.join(root_abs, "data", course, "notes")
    path = os.path.join(notes_dir, filename)
    if _has_reparse_in_path(root_abs, path):
        raise ValueError("路径包含符号链接或目录联接，已拒绝")
    try:
        inside = (os.path.commonpath([os.path.realpath(notes_dir), os.path.realpath(path)])
                  == os.path.realpath(notes_dir))
    except ValueError:
        inside = False
    if not inside:
        raise ValueError("非法路径")
    return path


def read_note(root, course, filename):
    """安全地读取一篇笔记 —— 只允许 data/<course>/notes/<file>.md。"""
    path = _note_path(root, course, filename)
    if not os.path.isfile(path):
        raise FileNotFoundError(filename)

    with io.open(path, encoding="utf-8") as fh:
        text = fh.read()
    meta, body = read_frontmatter(text)
    title = note_title(body, filename)
    body = strip_leading_h1(body, title)
    return {
        "title": title,
        "meta": meta,
        "body": body,
        "linked": linked_notes(root, body),
    }


def _split_note_lines(text):
    """拆成行，并返回正文起始行下标（跳过 YAML frontmatter）。"""
    lines = text.splitlines(keepends=True)
    body_start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                body_start = i + 1
                break
    return lines, body_start


def rename_note_title(root, course, filename, new_title):
    """改笔记标题：替换正文第一个 H1（没有 H1 就补一个），其余内容原样保留。

    标题就是页面上显示的名字（`note_title()` 取正文第一个 `# `）——只改这一行，
    不动 frontmatter（「来源」等关联信息）、不动文件名（回收站/链接/顺序都按文件名），
    也不动正文其它内容；换行风格（LF/CRLF）原样保留。原子写（临时文件 + replace）。
    """
    if not isinstance(new_title, str):
        raise ValueError("标题必须是文本")
    title = new_title.strip()
    if not title:
        raise ValueError("标题不能为空")
    if len(title) > NOTE_TITLE_MAX:
        raise ValueError("标题最多 %d 个字符" % NOTE_TITLE_MAX)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in title):
        raise ValueError("标题不能包含换行或控制字符")

    path = _note_path(root, course, filename)
    with _NOTES_WRITE_LOCK:
        if not os.path.isfile(path):
            raise FileNotFoundError(filename)
        with io.open(path, encoding="utf-8", newline="") as fh:
            text = fh.read()

        lines, body_start = _split_note_lines(text)
        hit = None
        for i in range(body_start, len(lines)):
            if lines[i].strip().startswith("# "):
                hit = i
                break
        if hit is not None:
            line = lines[hit]
            ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            lines[hit] = "# " + title + ending
        else:
            insert_at = body_start
            while insert_at < len(lines) and not lines[insert_at].strip():
                insert_at += 1
            block = "# " + title + "\n"
            if insert_at < len(lines):
                block += "\n"                 # 已有正文：标题与正文之间留空行
            elif lines and not lines[-1].endswith(("\n", "\r\n")):
                lines[-1] = lines[-1] + "\n"
                block = "\n" + block
            lines.insert(insert_at, block)
        new_text = "".join(lines)

        if new_text != text:
            fd, tmp = tempfile.mkstemp(prefix=".rename-", suffix=".tmp",
                                       dir=os.path.dirname(path))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                    fh.write(new_text)
                os.replace(tmp, path)
                tmp = None
            finally:
                if tmp and os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
    return {"file": filename, "title": title}


def _safe_project_path(root, rel):
    """把仓库内 POSIX 相对路径解析为绝对路径并拒绝越界。"""
    if not isinstance(rel, str) or not rel or "\\" in rel:
        raise ValueError("回收站路径无效")
    if any(part in ("", ".", "..") for part in rel.split("/")):
        raise ValueError("回收站路径包含非法片段")
    base = os.path.abspath(root)
    target = os.path.abspath(os.path.join(base, *rel.split("/")))
    if os.path.commonpath([base, target]) != base:
        raise ValueError("回收站路径越界")
    if os.path.commonpath([os.path.realpath(base), os.path.realpath(target)]) != os.path.realpath(base):
        raise ValueError("回收站路径经过链接跳出项目目录")
    return target


def _source_names(meta):
    sources = meta.get("来源") or []
    if isinstance(sources, str):
        sources = [sources]
    if not isinstance(sources, list):
        return []
    names = []
    for source in sources:
        if not isinstance(source, str):
            continue
        name = os.path.basename(source.replace("\\", "/"))
        if name == source or source.replace("\\", "/").endswith("/" + name):
            if name and name not in (".", "..") and name not in names:
                names.append(name)
    return names


def _capture_file(root, path, allowed_base):
    """登记可精确关联的音频/转写文件，记录状态供到期时再次核对。"""
    try:
        base = os.path.abspath(allowed_base)
        absolute = os.path.abspath(path)
        if os.path.commonpath([base, absolute]) != base:
            return None
        root_real = os.path.realpath(root)
        if (os.path.commonpath([root_real, os.path.realpath(absolute)]) != root_real
                or os.path.commonpath([os.path.realpath(base), os.path.realpath(absolute)])
                != os.path.realpath(base)):
            return None
        if _is_reparse_point(absolute) or not os.path.isfile(absolute):
            return None
        stat = os.stat(absolute, follow_symlinks=False)
        return {"path": os.path.relpath(absolute, root).replace(os.sep, "/"),
                "size": stat.st_size, "mtimeNs": getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9))}
    except (OSError, ValueError):
        return None


def _linked_source_files(root, course_dir, meta):
    """按课程 data_dir 和 frontmatter 来源精确查找转写稿及原音频。"""
    links = []
    transcript_dir = os.path.join(root, "transcripts", course_dir)
    audio_dir = os.path.join(root, "audio", course_dir)
    for source in _source_names(meta):
        stem, ext = os.path.splitext(source)
        if ext.lower() not in (".txt", ".srt", ".json") or not stem:
            continue
        for suffix in (".txt", ".srt", ".json"):
            item = _capture_file(root, os.path.join(transcript_dir, stem + suffix), transcript_dir)
            if item and item["path"] not in [x["path"] for x in links]:
                links.append(item)
        # 仅当该目录中恰好存在一个同 stem 音频时才关联，避免同名冲突时误删。
        try:
            matches = [os.path.join(audio_dir, n) for n in os.listdir(audio_dir)
                       if os.path.splitext(n)[0] == stem
                       and os.path.splitext(n)[1].lower() in TRASH_SOURCE_EXTS]
        except OSError:
            matches = []
        if len(matches) == 1:
            item = _capture_file(root, matches[0], audio_dir)
            if item and item["path"] not in [x["path"] for x in links]:
                links.append(item)
    return links


def _audio_paths_for_sources(root, course_dir, meta):
    """保守保护：某篇笔记引用了 stem，就把它在 audio/ 下同 stem 的所有音频都算"被引用"。

    ★ 为什么需要：`_linked_source_files()` 登记回收站时只在"该课程 audio/ 下
      恰好一个同 stem 音频"时才关联音频（为避免同名冲突误删）。如果之后用户
      又放入同名不同扩展名的音频、或另一篇在库笔记引用了同 stem 的转写稿，
      "唯一"条件不再成立 —— 此时若不保守保护，旧笔记永久删除时会把它的音频
      当成"无人引用"而删掉。这里只要笔记仍引用该 stem，就把同 stem 音频全部保护。
    """
    protected = set()
    if not isinstance(course_dir, str) or not course_dir:
        return protected
    stems = set()
    for source in _source_names(meta):
        stem, _ext = os.path.splitext(source)
        if stem:
            stems.add(stem)
    if not stems:
        return protected
    audio_dir = os.path.join(root, "audio", course_dir)
    try:
        names = os.listdir(audio_dir)
    except OSError:
        return protected
    for name in names:
        stem, ext = os.path.splitext(name)
        if stem in stems and ext.lower() in TRASH_SOURCE_EXTS:
            protected.add(os.path.relpath(os.path.join(audio_dir, name), root)
                          .replace(os.sep, "/"))
    return protected


def _trash_item_dir(root, item_id):
    if not re.fullmatch(r"[0-9a-f]{32}", str(item_id or "")):
        raise ValueError("回收站项目编号无效")
    path = os.path.join(root, ".cache", "trash", "notes", item_id)
    if os.path.commonpath([os.path.abspath(root), os.path.abspath(path)]) != os.path.abspath(root):
        raise ValueError("回收站路径无效")
    # 存储路径的中间层（.cache / .cache/trash / .cache/trash/notes）也不能是符号链接 /
    # Junction —— 否则移入/恢复会写到别的目录（例如另一门课的 notes）
    if _has_reparse_in_path(root, path):
        raise ValueError("回收站路径包含符号链接或目录联接")
    if _is_reparse_point(path) or os.path.commonpath([os.path.realpath(root), os.path.realpath(path)]) != os.path.realpath(root):
        raise ValueError("回收站目录无效")
    return path


def _read_trash_item(root, item_id):
    folder = _trash_item_dir(root, item_id)
    meta_path = os.path.join(folder, "item.json")
    with io.open(meta_path, encoding="utf-8") as fh:
        item = json.load(fh)
    if item.get("id") != item_id:
        raise ValueError("回收站记录编号不匹配")
    return folder, item


def trash_note(root, course, filename):
    """将课程 Markdown 移入回收站，原音频和转写稿保留原位。"""
    root = os.path.abspath(root)
    if not isinstance(course, str) or not course or validate_data_dir(course) != course:
        raise ValueError("课程目录名无效")
    if (not filename or os.path.basename(filename) != filename
            or not filename.endswith(".md") or ".." in filename or len(filename) > 240):
        raise ValueError("笔记文件名无效")
    source = os.path.join(root, "data", course, "notes", filename)
    _safe_project_path(root, os.path.relpath(source, root).replace(os.sep, "/"))
    # 与 read_note / rename 同一口径：课程目录、notes 目录、笔记文件各层都不能是
    # 符号链接 / Junction（_safe_project_path 只保证"realpath 仍在项目根内"，
    # 项目内的 junction 会跟着走去别的课程 —— 2026-12-22 审查发现）
    if _has_reparse_in_path(root, source):
        raise ValueError("路径包含符号链接或目录联接，已拒绝")
    if not os.path.isfile(source) or _is_reparse_point(source):
        raise FileNotFoundError(filename)
    with io.open(source, encoding="utf-8") as fh:
        text = fh.read()
    meta, _body = read_frontmatter(text)
    linked = _linked_source_files(root, course, meta)
    item_id = uuid.uuid4().hex
    folder = _trash_item_dir(root, item_id)
    os.makedirs(folder, exist_ok=False)
    now = datetime.datetime.now()
    item = {
        "id": item_id, "course": course, "filename": filename,
        "deletedAt": now.isoformat(timespec="seconds"),
        "expiresAt": (now + datetime.timedelta(days=TRASH_RETENTION_DAYS)).isoformat(timespec="seconds"),
        "linkedFiles": linked,
    }
    target_note = os.path.join(folder, filename)
    try:
        os.replace(source, target_note)
        temp = os.path.join(folder, ".item.tmp")
        with io.open(temp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(item, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp, os.path.join(folder, "item.json"))
    except BaseException:
        if os.path.isfile(target_note) and not os.path.exists(source):
            try:
                os.makedirs(os.path.dirname(source), exist_ok=True)
                os.replace(target_note, source)
            except OSError:
                pass
        try:
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass
        raise
    return {"id": item_id, "filename": filename, "expiresAt": item["expiresAt"],
            "linkedCount": len(linked)}


def list_trash(root):
    root = os.path.abspath(root)
    folder = os.path.join(root, ".cache", "trash", "notes")
    items = []
    if not os.path.isdir(folder):
        return items
    now = datetime.datetime.now()
    for item_id in os.listdir(folder):
        try:
            _item_folder, item = _read_trash_item(root, item_id)
            expires = datetime.datetime.fromisoformat(item["expiresAt"])
            item["daysLeft"] = max(0, int((expires - now).total_seconds() // 86400) + 1)
            items.append(item)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return sorted(items, key=lambda x: x.get("deletedAt", ""), reverse=True)


def restore_trash_note(root, item_id):
    root = os.path.abspath(root)
    folder, item = _read_trash_item(root, item_id)
    course, filename = item.get("course"), item.get("filename")
    if (not isinstance(course, str) or not course or ".." in course
            or "/" in course or "\\" in course or not isinstance(filename, str)
            or os.path.basename(filename) != filename or not filename.endswith(".md")):
        raise ValueError("回收站笔记路径无效")
    if validate_data_dir(course) != course:
        raise ValueError("回收站课程目录无效")
    source = os.path.join(folder, filename)
    target = os.path.join(root, "data", course, "notes", filename)
    _safe_project_path(root, os.path.relpath(target, root).replace(os.sep, "/"))
    # 与 trash_note / read_note 同口径：目标路径各层不能是符号链接 / Junction
    if _has_reparse_in_path(root, target):
        raise ValueError("路径包含符号链接或目录联接，已拒绝")
    if os.path.exists(target):
        raise FileExistsError("原位置已存在同名笔记；请先改名或移走它")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.replace(source, target)
    import shutil
    shutil.rmtree(folder, ignore_errors=True)
    return {"restored": True, "course": course, "filename": filename}


def _active_source_paths(root, exclude_trash_id=None):
    active, trashed = set(), set()
    data_root = os.path.join(root, "data")
    if os.path.isdir(data_root):
        for course in os.listdir(data_root):
            notes_dir = os.path.join(data_root, course, "notes")
            if not os.path.isdir(notes_dir):
                continue
            for filename in os.listdir(notes_dir):
                if not filename.endswith(".md"):
                    continue
                try:
                    with io.open(os.path.join(notes_dir, filename), encoding="utf-8") as fh:
                        meta, _ = read_frontmatter(fh.read())
                    active.update(x["path"] for x in _linked_source_files(root, course, meta))
                    # 同 stem 音频保守保护（详见 _audio_paths_for_sources）
                    active.update(_audio_paths_for_sources(root, course, meta))
                except OSError:
                    continue
    for item in list_trash(root):
        if item.get("id") == exclude_trash_id:
            continue
        trashed.update(x.get("path") for x in item.get("linkedFiles", []) if x.get("path"))
        # 回收站里的笔记正文也读「来源」，保守保护其同 stem 音频
        try:
            folder = _trash_item_dir(root, item.get("id"))
            filename = item.get("filename")
            course = item.get("course")
            if isinstance(filename, str) and isinstance(course, str):
                md = os.path.join(folder, os.path.basename(filename))
                if os.path.isfile(md):
                    with io.open(md, encoding="utf-8") as fh:
                        meta, _ = read_frontmatter(fh.read())
                    trashed.update(_audio_paths_for_sources(root, course, meta))
        except (OSError, ValueError, TypeError):
            continue
    return active, trashed


def permanently_delete_trash_note(root, item_id):
    """永久删除回收站笔记及未被其它笔记引用且未变化的关联源文件。"""
    import shutil
    root = os.path.abspath(root)
    folder, item = _read_trash_item(root, item_id)
    filename = item.get("filename")
    course = item.get("course")
    if (not isinstance(filename, str) or os.path.basename(filename) != filename
            or not filename.endswith(".md") or ".." in filename
            or not isinstance(course, str) or validate_data_dir(course) != course):
        raise ValueError("回收站记录中的笔记路径无效")
    active, other_trash = _active_source_paths(root, exclude_trash_id=item_id)
    current_note = os.path.join(folder, filename)
    if os.path.isfile(current_note):
        os.unlink(current_note)
    removed, preserved = [], []
    for linked in item.get("linkedFiles") or []:
        rel = linked.get("path") if isinstance(linked, dict) else None
        if not isinstance(rel, str):
            continue
        # 只允许删除登记在 audio/<course>/ 或 transcripts/<course>/ 下的文件。
        parts = rel.split("/")
        if (len(parts) != 3 or parts[0] not in ("audio", "transcripts")
                or parts[1] != course or parts[1] in (".", "..")):
            preserved.append(rel)
            continue
        ext = os.path.splitext(parts[-1])[1].lower()
        if ((parts[0] == "audio" and ext not in TRASH_SOURCE_EXTS)
                or (parts[0] == "transcripts" and ext not in (".txt", ".srt", ".json"))):
            preserved.append(rel)
            continue
        if rel in active or rel in other_trash:
            preserved.append(rel)
            continue
        try:
            path = _safe_project_path(root, rel)
            stat = os.stat(path, follow_symlinks=False)
            if (_is_reparse_point(path) or _has_reparse_in_path(root, path)
                    or stat.st_size != linked.get("size")
                    or getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9)) != linked.get("mtimeNs")):
                preserved.append(rel)
                continue
            os.unlink(path)
            removed.append(rel)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            preserved.append(rel)
    shutil.rmtree(folder, ignore_errors=True)
    return {"deleted": True, "removedFiles": removed, "preservedFiles": preserved}


def cleanup_trash(root):
    """服务启动及回收站访问时清理到期项目。"""
    now = datetime.datetime.now()
    for item in list_trash(root):
        try:
            expires = datetime.datetime.fromisoformat(item["expiresAt"])
            if expires <= now:
                permanently_delete_trash_note(root, item["id"])
        except (OSError, ValueError, KeyError):
            continue


def _deepseek_settings(root):
    """读取当前项目实际配置的 DeepSeek 模型和基础 URL，不包含密钥。"""
    module = _jobs()._import_summarize(root)
    dotenv, dotenv_path = module.load_project_dotenv()
    _defaults, _courses = module.parse_courses_yaml(os.path.join(root, "courses.yaml"))
    model, _model_source = module.resolve_setting(
        None, "DEEPSEEK_MODEL", dotenv, module.DEFAULT_MODEL,
        project_value=_defaults.get("summary_model"))
    base_url, _url_source = module.resolve_setting(
        None, "DEEPSEEK_BASE_URL", dotenv, module.DEFAULT_BASE_URL)
    return model, base_url, dotenv, dotenv_path


def _get_api_key(root, dotenv=None, dotenv_path=None):
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import secrets_store
    saved = secrets_store.load_api_key()
    if saved:
        return saved, "本机加密保存"
    module = _jobs()._import_summarize(root)
    return module.resolve_api_key(None, dotenv, dotenv_path)


def api_settings_status(root):
    model, _base, dotenv, dotenv_path = _deepseek_settings(root)
    key, source = _get_api_key(root, dotenv, dotenv_path)
    return {"apiKeyConfigured": bool(key),
            "apiKeySource": source or "未配置",
            "model": model}


def test_deepseek_connection(root):
    """仅 GET /models：验证认证和当前配置模型是否可用，不发送用户文本。"""
    model, base_url, dotenv, dotenv_path = _deepseek_settings(root)
    key, _source = _get_api_key(root, dotenv, dotenv_path)
    if not key:
        raise ValueError("请先保存 API Key，或配置 .env / DEEPSEEK_API_KEY")
    parsed = urllib.parse.urlsplit(base_url)
    if (parsed.scheme.lower() != "https" or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("DeepSeek API 地址必须是 HTTPS 地址")
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname in ("localhost",) or hostname.endswith((".localhost", ".local")):
        raise ValueError("为保护 API Key，连接测试不接受本机或 .local 地址")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("为保护 API Key，连接测试不接受私有或本机 IP 地址")
    # ★ 非规范写法的 IP 字面量（`127.1`、`0x7f000001`、`2130706433`、`0177.0.0.1`）：
    #   ipaddress 认不出来（address 为 None），但系统解析器可能当成本机/内网地址。
    #   这里用"必须是带点的常规域名，且不是纯数字/0x 形式"把它们拒掉。
    #   残余风险：真正解析到私网的域名（内网 DNS / DNS rebinding）需要 DNS 解析后
    #   再校验 getaddrinfo，本轮未做 —— API 地址来自本地配置而非 HTTP 参数。
    if "." not in hostname or re.fullmatch(r"[0-9x.]+", hostname):
        raise ValueError("为保护 API Key，连接测试不接受本机或私有地址")
    url = base_url.rstrip("/") + "/models"
    request = urllib.request.Request(
        url, headers={"Authorization": "Bearer " + key,
                      "Accept": "application/json"}, method="GET")
    try:
        opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(request, timeout=20) as response:
            if response.status != 200:
                raise RuntimeError("模型列表请求失败（HTTP %d）" % response.status)
            raw = response.read(1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        reasons = {401: "API Key 未通过认证",
                   403: "账号没有访问模型列表的权限",
                   404: "模型列表接口不存在，请检查 API 地址",
                   429: "请求频率受限，请稍后重试"}
        raise RuntimeError("%s（HTTP %d）" % (reasons.get(exc.code, "连接测试失败"), exc.code)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", None)
        detail = str(reason) if reason else type(exc).__name__
        raise RuntimeError("无法连接 DeepSeek API：%s" % detail) from None
    if len(raw) > 1024 * 1024:
        raise RuntimeError("模型列表响应超过安全上限")
    try:
        payload = json.loads(raw.decode("utf-8"))
        models = [entry.get("id") for entry in payload.get("data", [])
                  if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
    except (UnicodeDecodeError, ValueError, AttributeError):
        raise RuntimeError("模型列表响应格式无效") from None
    return {"authenticated": True, "model": model,
            "modelAvailable": model in models,
            "availableModels": models}


def _deepseek_preflight_error(root, extra_hint=""):
    """任务入队前验证已保存的 API Key 与模型可用性；返回 None 表示通过。

    返回的错误文案只包含连接测试异常原因与模型名，不包含 API Key 原文。
    """
    try:
        conn = test_deepseek_connection(root)
    except (ValueError, RuntimeError) as exc:
        return ("DeepSeek API Key 无效或连接测试失败：%s。"
                "请先在左侧「AI 与 API 设置」更新并测试连接后再开始处理。%s"
                % (exc, extra_hint))
    if not conn.get("modelAvailable", False):
        return ("DeepSeek 模型不可用：当前配置的模型「%s」不在可用模型列表中。"
                "请先在左侧「AI 与 API 设置」更新并测试连接后再开始处理。%s"
                % (conn.get("model", ""), extra_hint))
    return None


def _remove_uploaded_temp(root, audio_path):
    """清理任务提交失败后遗留的 Web UI 上传暂存文件。"""
    upload_root = os.path.abspath(os.path.join(root, ".cache", "uploads"))
    target = os.path.abspath(str(audio_path or ""))
    try:
        if (os.path.commonpath([upload_root, target]) == upload_root
                and os.path.isfile(target) and not _is_reparse_point(target)):
            os.unlink(target)
    except (OSError, ValueError):
        pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Don't forward the bearer key to a host returned by an HTTP redirect."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def linked_notes(root, body):
    """找出正文里用 [[...]] 或 [文本](文件.md) 引用的其它笔记名。"""
    names = set()
    for m in re.finditer(r"\[\[([^\]|]+)", body):
        names.add(m.group(1).strip())
    for m in re.finditer(r"\]\(([^)]+\.md)\)", body):
        names.add(os.path.splitext(os.path.basename(m.group(1)))[0])
    return sorted(names)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "classnote-webui/0.2"

    # ---- 由 main() 注入 ----
    root = DEFAULT_ROOT
    # 本次运行随机生成的本地 token（不落盘、不进日志、不进 URL）
    token = None
    # 允许的 Host 头（含端口）。用于防 DNS rebinding。
    allowed_hosts = frozenset()

    # =====================================================================
    # 信任边界
    #
    # 只监听 127.0.0.1 并不能挡住"本机上的恶意网页"和 DNS rebinding：
    #   * 恶意页面可以直接向 127.0.0.1 发请求（CSRF）；
    #   * 攻击者可以把域名解析到 127.0.0.1，正常浏览器会当成同源。
    # 所以每个请求都要过三道门：Host → Origin/Sec-Fetch-Site → （写操作）token。
    # =====================================================================

    def _guard_host(self):
        """只接受明确的本机主机名 + 实际端口，挡住 DNS rebinding。"""
        host = (self.headers.get("Host") or "").strip().lower()
        if host and host in self.allowed_hosts:
            return True
        self._error("非法 Host：这个服务只接受本机访问", 403)
        return False

    def _guard_origin(self):
        """拒绝跨站来源。token 才是主防线，这里是第二道。"""
        origin = (self.headers.get("Origin") or "").strip().rstrip("/").lower()
        if origin:
            ok = any(origin in ("http://" + h, "https://" + h)
                     for h in self.allowed_hosts)
            if not ok:
                self._error("拒绝跨站请求", 403)
                return False
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site not in ("same-origin", "none"):
            self._error("拒绝跨站请求", 403)
            return False
        return True

    def _guard_token(self):
        """写操作必须携带本地 token（防 CSRF 的核心手段）。

        ★ 必须按 **bytes** 比较：`secrets.compare_digest` 对含非 ASCII 字符的
          `str` 会抛 `TypeError`（HTTP 头按 latin-1 解码，`X-Classnote-Token: "\\xe9"`
          这种就能触发）。该守卫在 do_POST 的 try 之外，异常会直接冒到框架层，
          客户端只看到连接被重置、拿不到 403 JSON，日志里还刷一坨 traceback。
          按字节比较后，非法令牌一律走正常的 403 分支。
        """
        given = (self.headers.get("X-Classnote-Token") or "").strip()
        try:
            ok = bool(self.token and given) and secrets.compare_digest(
                given.encode("utf-8", "surrogatepass"),
                self.token.encode("utf-8", "surrogatepass"))
        except (UnicodeError, TypeError, ValueError):
            ok = False
        if ok:
            return True
        self._error("缺少或错误的本地令牌", 403)
        return False

    def _guard_json_body(self):
        """JSON 接口强制 application/json，堵住 text/plain 的"简单请求"CSRF。"""
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._error("这个接口要求 Content-Type: application/json", 415)
            return False
        return True

    def _content_length(self, limit):
        """读取并校验 Content-Length。返回 None 表示已经回过错误。"""
        raw = self.headers.get("Content-Length")
        if raw is None:
            return 0
        try:
            n = int(raw)
        except (TypeError, ValueError):
            self._error("Content-Length 不合法", 400)
            return None
        if n < 0:
            self._error("Content-Length 不合法", 400)
            return None
        if n > limit:
            self._error("请求体过大（上限 %d 字节）" % limit, 413)
            return None
        return n

    # ---- 工具 ----

    def log_message(self, fmt, *args):
        sys.stderr.write("  %s\n" % (fmt % args))

    def _drain_pending_body(self, limit=64 * 1024):
        """丢弃尚未读取的请求体（只在"还没读 body 就要回错误"时用）。

        ★ 为什么需要：服务端在读完请求体之前就回 4xx 并关闭连接时，Windows 上
          客户端可能仍在内核缓冲区里留着未读数据 —— 关闭连接会触发 RST，客户端
          拿到的是 `ConnectionAbortedError / WinError 10053` 而不是 400/403 的 JSON。
          本地测试（`test_upload` 的坏扩展名、`test_security` 的跨站 Origin）在
          CPU 被转写任务占满时就会偶发这种失败。
          在早拒响应前把未读的少量 body 读掉再回响应，客户端就能正常读到错误。
          上限 64 KiB：只覆盖正常的 JSON / 小请求；超大上传被拒时不陪它读完。
        """
        pending = getattr(self, "_body_pending", None)
        self._body_pending = None
        if not pending:
            return
        remaining = min(int(pending), limit)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 8192))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (OSError, ValueError):
            pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self._drain_pending_body()
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False, indent=2))

    def _error(self, msg, code=400):
        self._json({"error": msg}, code)

    # ---- 路由 ----

    def do_GET(self):
        self._body_pending = None
        if not self._guard_host():
            return
        if not self._guard_origin():
            return

        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                return self._serve_index()
            if path == "/api/courses":
                return self._json({"root": self.root, "courses": list_courses(self.root)})
            if path == "/api/note":
                note = read_note(
                    self.root,
                    (query.get("course") or [""])[0],
                    (query.get("file") or [""])[0],
                )
                return self._json(note)
            if path == "/api/jobs":
                # 模块 6：访问任务列表时也触发过期清理（服务启动时还会清一次）。
                # 这样即使服务跑了很久，打开页面也能看到过期的记录被清掉。
                _jobs().cleanup_expired(self.root)
                kind = (query.get("kind") or [""])[0].strip().lower() or None
                if kind not in (None, "course", "standalone"):
                    kind = None
                try:
                    limit = int((query.get("limit") or ["20"])[0])
                except (TypeError, ValueError):
                    limit = 20
                limit = max(1, min(limit, 200))
                return self._json({"jobs": _jobs().list_jobs(limit, kind=kind)})
            if path == "/api/standalone":
                _jobs().cleanup_expired(self.root)
                jobs = _jobs().list_jobs(200)
                return self._json({"jobs": [j for j in jobs if j.get("kind") == "standalone"]})
            if path == "/api/trash":
                with _TRASH_LOCK:
                    cleanup_trash(self.root)
                    return self._json({"items": list_trash(self.root)})
            if path == "/api/settings":
                return self._json(api_settings_status(self.root))
            if path == "/api/models/downloads":
                import model_downloads
                return self._json({"downloads": model_downloads.status()})
            if path == "/api/runtime":
                return self._json(_jobs().runtime_status(self.root))
            if path == "/api/gpu/addon":
                return self._json(_gpu_addon().status(self.root))
            if path.startswith("/api/jobs/"):
                tail = path[len("/api/jobs/"):].strip("/").split("/")
                jid = tail[0]
                root_abs = os.path.realpath(self.root)
                if len(tail) == 2 and tail[1] == "log":
                    job = _jobs().status(jid)
                    if not (job.get("logFile") or "").strip():
                        # 还没登记日志（提交前/旧记录）：不存在，不是路径非法
                        return self._error("任务日志不存在或已清理", 404)
                    target = os.path.realpath(os.path.join(root_abs, job.get("logFile") or ""))
                    # ★ 日志只可能放在 <root>/logs/（课程任务）或
                    #   <root>/.cache/standalone/<id>/（单录音任务）。
                    #   旧写法只校验"在项目根内"：状态文件被篡改成 logFile 指向
                    #   .env / courses.yaml 时，这个接口会把它们读出来。
                    #   同时拒绝 logs / .cache/standalone 本身是符号链接/Junction。
                    inside_root = False
                    for sub in ("logs", os.path.join(".cache", "standalone")):
                        base = os.path.join(root_abs, sub)
                        if os.path.realpath(base) != base:
                            continue          # 目录被换成链接/Junction：不认
                        try:
                            if os.path.commonpath([base, target]) == base:
                                inside_root = True
                                break
                        except ValueError:
                            continue
                    if not inside_root:
                        return self._error("任务日志路径无效", 400)
                    if not os.path.isfile(target):
                        return self._error("任务日志不存在或已清理", 404)
                    with open(target, "rb") as fh:
                        # ★ 多读 4 字节并从字节边界回退：
                        #   seek(size - 512K) 可能正好切在多字节 UTF-8 字符中间，
                        #   用 errors="replace" 会在开头塞一个 U+FFFD（编码后 3 字节），
                        #   导致响应体超过 512 KiB 上限且开头是乱码。
                        #   这里按 ignore 丢弃残缺字符，再按字节上限从尾部裁剪。
                        fh.seek(max(0, os.path.getsize(target) - 512 * 1024))
                        content = fh.read(512 * 1024 + 4).decode("utf-8", "ignore")
                    body = content.encode("utf-8")
                    if len(body) > 512 * 1024:
                        body = body[-512 * 1024:]
                        # 裁剪后可能再次切坏字符：丢弃开头残缺字节
                        body = body.decode("utf-8", "ignore").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if len(tail) == 2 and tail[1] == "export":
                    job = _jobs().status(jid)
                    allowed = {"note": "笔记.md", "transcript": "转写稿.txt",
                               "srt": "字幕.srt", "json": "时间戳.json",
                               "summary": "AI总结.md"}
                    included = []
                    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024,
                                                       mode="w+b") as archive:
                        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
                            for key, label in allowed.items():
                                rel = (job.get("outputs") or {}).get(key)
                                if not rel:
                                    continue
                                target = os.path.realpath(os.path.join(root_abs, rel))
                                try:
                                    inside_root = os.path.commonpath([root_abs, target]) == root_abs
                                except ValueError:
                                    inside_root = False
                                if not inside_root or not os.path.isfile(target):
                                    continue
                                bundle.write(target, "结果/" + label)
                                included.append(label)
                            if not included:
                                return self._error("任务还没有可导出的结果", 409)
                            manifest = {"taskId": job["id"], "state": job["state"],
                                        "audioName": job.get("audio", ""),
                                        "course": job.get("courseName", ""),
                                        "model": job.get("model", ""),
                                        "language": job.get("language", ""),
                                        "files": included,
                                        "note": "为保护隐私，导出包不包含原始音频或技术日志。"}
                            bundle.writestr("任务信息.json", json.dumps(
                                manifest, ensure_ascii=False, indent=2))
                        archive.seek(0, os.SEEK_END)
                        size = archive.tell()
                        archive.seek(0)
                        filename = urllib.parse.quote("classnote-任务-%s.zip" % jid)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/zip")
                        self.send_header("Content-Length", str(size))
                        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % filename)
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        try:
                            while True:
                                block = archive.read(1024 * 1024)
                                if not block:
                                    break
                                self.wfile.write(block)
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                    return
                if len(tail) == 2 and tail[1] == "download":
                    kind = (query.get("file") or [""])[0]
                    job = _jobs().status(jid)
                    allowed = {"audio": (job.get("downloads") or {}).get("audio"),
                               **job.get("outputs", {})}
                    rel = allowed.get(kind)
                    if not rel:
                        return self._error("这个任务没有该下载文件", 404)
                    # ★ 与 /log、/export 一致：用 realpath + realpath(root) 校验。
                    #   旧写法 abspath 会跟随符号链接/Junction 出项目；而且
                    #   commonpath([self.root(可能相对), target(绝对)]) 会抛
                    #   ValueError → 500。
                    root_abs = os.path.realpath(self.root)
                    target = os.path.realpath(os.path.join(root_abs, rel))
                    try:
                        inside = os.path.commonpath([root_abs, target]) == root_abs
                    except ValueError:
                        inside = False
                    if not inside:
                        return self._error("下载路径无效", 400)
                    return self._serve_download(target)
                return self._json(_jobs().status(jid))

            if path in ("/favicon.ico", "/icon.ico"):
                icon = os.path.join(HERE, "icon.ico")
                if os.path.isfile(icon):
                    return self._serve_file(icon)
                return self._send(204, b"", "image/x-icon")

            # ★ 静态资源**白名单**：只暴露界面真正需要的文件。
            #   不要用"webui 目录内文件都能下载"的兜底 —— 那会把 _server.out、
            #   logs/、build_ppt.py、截图、__pycache__ 甚至以后误放的配置
            #   一起暴露出去。新增资源时请显式加到这里。
            return self._error("没有这个地址: %s" % path, 404)
        except FileNotFoundError as exc:
            return self._error("找不到: %s" % exc, 404)
        except KeyError as exc:
            return self._error("没有这个任务: %s" % exc, 404)
        except ValueError as exc:
            return self._error(str(exc), 400)
        except Exception as exc:                        # noqa: BLE001
            return self._error("服务器内部错误: %s" % exc, 500)

    def do_POST(self):
        # 记录未读请求体长度：早拒（Host/Origin/token/Content-Type/长度/扩展名…）时
        # 由 _send → _drain_pending_body 先丢弃少量未读 body 再回错误。
        try:
            pending = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            pending = 0
        self._body_pending = pending if pending > 0 else None
        if not self._guard_host():
            return
        if not self._guard_origin():
            return
        if not self._guard_token():
            return

        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)

        try:
            # 上传的 body 是原始字节，不走 JSON 分支
            if path == "/api/upload":
                return self._handle_upload()

            # 其余接口一律 JSON
            if not self._guard_json_body():
                return
            length = self._content_length(MAX_JSON_BYTES)
            if length is None:
                return
            raw = self.rfile.read(length) if length else b""
            self._body_pending = None          # 请求体已读完，之后回错不需要再丢弃
            payload = json.loads(raw.decode("utf-8")) if raw else {}

            if path == "/api/portable/export" and os.environ.get("CLASSNOTE_CODE_ROOT"):
                import portable_data
                cache = os.path.join(self.root, ".cache")
                if _has_reparse_in_path(self.root, cache):
                    return self._error("缓存目录包含链接", 409)
                os.makedirs(cache, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix="export-", dir=cache) as folder:
                    target = os.path.join(folder, "classnote-backup.zip")
                    try:
                        portable_data.export_data(self.root, target)
                    except ValueError as exc:
                        return self._error(str(exc), 409)
                    return self._serve_download(target)

            if path == "/api/portable/stop" and os.environ.get("CLASSNOTE_CODE_ROOT"):
                import model_downloads
                if (any(j["state"] in ("queued", "running") for j in _jobs().list_jobs(1000))
                        or any(t["state"] == "downloading" for t in model_downloads.status())
                        or _gpu_addon().is_downloading(self.root)):
                    return self._error("请先等待任务和模型下载结束", 409)
                self._json({"stopping": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            if path == "/api/models/download":
                import model_downloads
                task = model_downloads.start(self.root, payload.get("model"), _jobs(),
                    lambda root, target: not _has_reparse_in_path(root, target))
                return self._json(task, 202)
            if path == "/api/models/delete":
                import model_downloads
                try:
                    result = model_downloads.delete(self.root, payload.get("model"), _jobs(),
                        lambda root, target: not _has_reparse_in_path(root, target))
                except OSError:
                    return self._error("模型文件被占用或无法删除，请检查目录后重试", 409)
                return self._json(result)
            if path == "/api/models/download/cancel":
                import model_downloads
                return self._json(model_downloads.cancel(payload.get("model")))
            if path == "/api/gpu/addon/download":
                try:
                    task = _gpu_addon().start(self.root)
                except (ValueError, RuntimeError) as exc:
                    return self._error(str(exc), 400)
                return self._json(task, 202)
            if path == "/api/gpu/addon/cancel":
                try:
                    return self._json(_gpu_addon().cancel(self.root))
                except (ValueError, RuntimeError) as exc:
                    return self._error(str(exc), 400)
            if path == "/api/gpu/addon/remove":
                try:
                    return self._json(_gpu_addon().remove(self.root))
                except (ValueError, RuntimeError) as exc:
                    return self._error(str(exc), 400)
                except OSError:
                    return self._error("GPU 运行包文件被占用或无法删除，请关闭相关程序后重试", 409)
            if path == "/api/process":
                audio = (payload.get("path") or "").strip().strip('"')
                course_id = (payload.get("courseId") or "").strip()
                language = (payload.get("language") or "").strip() or None
                model = (payload.get("model") or "").strip() or None
                if not audio:
                    return self._error("请填音频路径")
                if not course_id:
                    return self._error("请选课程")
                key, _source = _get_api_key(self.root)
                if not key:
                    return self._error(
                        "尚未配置 DeepSeek API Key，请先在左侧「AI 与 API 设置」中保存后再开始处理",
                        400)
                preflight_error = _deepseek_preflight_error(self.root)
                if preflight_error:
                    return self._error(preflight_error, 400)
                try:
                    job_id = _jobs().submit(self.root, audio, course_id,
                                            language=language, model=model,
                                            device=payload.get("device") or None)
                except ValueError as exc:
                    return self._error(str(exc), 400)
                except _jobs().JobQueueFull as exc:
                    # 排队满了要明确告诉用户"没排上"，而不是假装成功
                    return self._error(str(exc), 429)
                except _jobs().DiskSpaceLow as exc:
                    return self._error(str(exc), 507)
                return self._json({"id": job_id}, 202)

            if path == "/api/standalone":
                audio = (payload.get("path") or "").strip().strip('"')
                if not audio:
                    return self._error("请先选择或上传录音")
                ai_summary = bool(payload.get("aiSummary", False))
                if ai_summary:
                    key, _source = _get_api_key(self.root)
                    if not key:
                        _remove_uploaded_temp(self.root, audio)
                        return self._error(
                            "尚未配置 DeepSeek API Key，请先在左侧「AI 与 API 设置」中保存后再开始处理"
                            "（或关闭「AI 总结」后仅转写）",
                            400)
                    preflight_error = _deepseek_preflight_error(
                        self.root, "（或关闭「AI 总结」后仅转写）")
                    if preflight_error:
                        _remove_uploaded_temp(self.root, audio)
                        return self._error(preflight_error, 400)
                try:
                    job_id = _jobs().submit_standalone(
                        self.root, audio,
                        language=payload.get("language") or "auto",
                        ai_summary=ai_summary,
                        model=payload.get("model") or None,
                        device=payload.get("device") or None)
                except _jobs().JobQueueFull as exc:
                    _remove_uploaded_temp(self.root, audio)
                    return self._error(str(exc), 429)
                except _jobs().DiskSpaceLow as exc:
                    _remove_uploaded_temp(self.root, audio)
                    return self._error(str(exc), 507)
                except ValueError as exc:
                    _remove_uploaded_temp(self.root, audio)
                    return self._error(str(exc), 400)
                except OSError as exc:
                    _remove_uploaded_temp(self.root, audio)
                    return self._error("无法保存独立任务文件：%s" % exc, 500)
                return self._json({"id": job_id}, 202)

            if path == "/api/settings/device":
                try:
                    return self._json(set_default_device(self.root, payload.get("device")))
                except ValueError as exc:
                    return self._error(str(exc), 400)

            if path == "/api/settings/api-key":
                if HERE not in sys.path:
                    sys.path.insert(0, HERE)
                import secrets_store
                secrets_store.save_api_key(payload.get("apiKey"))
                return self._json({"saved": True})

            if path == "/api/settings/api-key/delete":
                if HERE not in sys.path:
                    sys.path.insert(0, HERE)
                import secrets_store
                return self._json({"deleted": secrets_store.delete_api_key()})

            if path == "/api/settings/test-connection":
                return self._json(test_deepseek_connection(self.root))

            if path == "/api/notes/trash":
                with _TRASH_LOCK:
                    result = trash_note(self.root,
                                        payload.get("course") or "",
                                        payload.get("file") or "")
                return self._json(result, 201)

            if path == "/api/notes/rename":
                # 改笔记标题（正文第一个 H1）；文件名、frontmatter、正文不动
                return self._json(rename_note_title(
                    self.root,
                    payload.get("course") or "",
                    payload.get("file") or "",
                    payload.get("title")))

            if path == "/api/notes/reorder":
                # 保存课程笔记的手动显示顺序（只传文件名列表，可只传一部分）
                return self._json({"ok": True, "order": reorder_notes(
                    self.root, payload.get("course") or "", payload.get("files"))})

            if path.startswith("/api/trash/") and path.endswith("/restore"):
                item_id = path[len("/api/trash/"):-len("/restore")].strip("/")
                with _TRASH_LOCK:
                    result = restore_trash_note(self.root, item_id)
                return self._json(result)

            if path.startswith("/api/trash/") and path.endswith("/delete"):
                item_id = path[len("/api/trash/"):-len("/delete")].strip("/")
                with _TRASH_LOCK:
                    result = permanently_delete_trash_note(self.root, item_id)
                return self._json(result)

            if path == "/api/courses":
                info = add_course(
                    self.root,
                    payload.get("id") or "",
                    payload.get("name") or "",
                    payload.get("dataDir") or "",
                    payload.get("language") or "zh",
                    payload.get("category") or "school",
                )
                return self._json(info, 201)

            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                jid = path[len("/api/jobs/"):-len("/cancel")].strip("/")
                return self._json({"cancelled": bool(_jobs().cancel(jid))})

            if path.startswith("/api/jobs/") and path.endswith("/retry"):
                jid = path[len("/api/jobs/"):-len("/retry")].strip("/")
                new_id = _jobs().retry_job(jid)
                if not new_id:
                    return self._error("只有失败或中断的任务可以重试", 409)
                return self._json({"id": new_id}, 202)

            if path.startswith("/api/jobs/") and path.endswith("/delete"):
                jid = path[len("/api/jobs/"):-len("/delete")].strip("/")
                try:
                    deleted = _jobs().delete_job(jid)
                except OSError as exc:
                    # 例如文件被 Windows 占用（WinError 32）："暂时删不掉"不是内部错误；
                    # delete_job 失败时不会动任务记录，用户关掉占用程序后可直接重试。
                    return self._error(
                        "文件被占用或无法删除：%s（请关闭占用它的程序后重试）" % exc, 409)
                if not deleted:
                    return self._error("任务正在运行，或不存在；只有已结束的任务可以删除", 409)
                return self._json({"deleted": True})

            return self._error("没有这个地址: %s" % path, 404)
        except _jobs().DiskSpaceLow as exc:
            return self._error(str(exc), 507)
        except FileNotFoundError as exc:
            return self._error("找不到: %s" % exc, 404)
        except KeyError as exc:
            return self._error("没有这个任务: %s" % exc, 404)
        except FileExistsError as exc:
            # 恢复笔记时原位置已有同名文件 —— 这是"冲突"，不是服务器内部错误。
            return self._error(str(exc), 409)
        except ValueError as exc:
            return self._error(str(exc), 400)
        except Exception as exc:                        # noqa: BLE001
            return self._error("服务器内部错误: %s" % exc, 500)

    def _handle_upload(self):
        """接收音频上传：流式写盘，绝不一次性读进内存。

        ★ 旧实现按 Content-Length 一次性 `read()` 再写盘：两小时的录音
          能到几百 MB，多开几个任务就把内存吃光了。
        ★ 校验顺序：文件名 → 长度 → 流式写 → 内容探测。
          任何一步失败都**只清理本次新建的文件**。
        """
        length = self._content_length(MAX_UPLOAD_BYTES)
        if length is None:
            return                                  # 已经回过错误
        if length <= 0:
            return self._error("文件是空的", 400)

        raw_name = urllib.parse.unquote(self.headers.get("X-Filename") or "")
        name = os.path.basename(raw_name.replace("\\", "/")).strip()
        if not name:
            return self._error("缺少文件名")
        if not re.search(r"\.(%s)$" % "|".join(
                e.lstrip(".") for e in AUDIO_UPLOAD_EXTS), name, re.I):
            return self._error("不认的音频扩展名：%s" % name)
        if len(name) > 120:
            return self._error("文件名太长（最多 120 个字符）")

        updir = os.path.join(self.root, ".cache", "uploads")
        try:
            os.makedirs(updir, exist_ok=True)
        except OSError as exc:
            return self._error("创建上传目录失败：%s" % exc, 500)

        dest = None
        fh = None
        written = 0
        try:
            dest, fh = create_unique_file(updir, name)
            self._body_pending = None      # 马上开始读 body；之后回错不再尝试丢弃
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(UPLOAD_CHUNK, remaining))
                if not chunk:
                    raise IOError("接收中断：只收到 %d / %d 字节"
                                  % (written, length))
                written += len(chunk)
                # 双保险：即便 Content-Length 撒谎也不会无限写下去
                if written > MAX_UPLOAD_BYTES:
                    raise IOError("超过上传上限")
                fh.write(chunk)
                remaining -= len(chunk)
            fh.flush()
            os.fsync(fh.fileno())
        except BaseException as exc:
            # ★ Windows 上必须先关闭句柄才能删除文件（否则 WinError 32）
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
                fh = None
            if dest and os.path.isfile(dest):
                try:
                    os.unlink(dest)      # 只清理本次新建的这个文件
                except OSError:
                    pass
            if isinstance(exc, IOError):
                return self._error("上传失败：%s" % exc, 400)
            raise
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass

        # 内容探测：扩展名对了还不够，文件头也得像音频
        kind = sniff_audio_container(dest)
        if not kind:
            try:
                os.unlink(dest)          # 句柄已关闭，可以安全删除
            except OSError:
                pass
            return self._error(
                "这个文件的内容不是可识别的音频（扩展名和实际内容不符）", 400)

        return self._json({"path": dest, "bytes": written, "container": kind}, 201)

    def _serve_index(self):
        """返回前端页面，并把本次运行的 token 注入进去。

        token 只通过这个页面进入前端，不放进 URL、不落盘、不打日志。
        """
        path = os.path.join(HERE, "index.html")
        if not os.path.isfile(path):
            return self._error("找不到页面", 404)
        with open(path, "rb") as fh:
            data = fh.read()
        data = data.replace(TOKEN_PLACEHOLDER.encode("ascii"),
                            (self.token or "").encode("utf-8"))
        self._send(200, data, "text/html; charset=utf-8")

    def _serve_file(self, path):
        if not os.path.isfile(path):
            return self._error("找不到页面", 404)
        ext = os.path.splitext(path)[1].lower()
        with open(path, "rb") as fh:
            data = fh.read()
        self._send(200, data, CONTENT_TYPES.get(ext, "application/octet-stream"))

    def _serve_download(self, path):
        """流式下载任务产物，避免大录音一次性读入内存。"""
        if not os.path.isfile(path):
            return self._error("文件已不存在或已清理", 404)
        size = os.path.getsize(path)
        name = os.path.basename(path)
        quoted = urllib.parse.quote(name)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % quoted)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                while True:
                    block = fh.read(1024 * 1024)
                    if not block:
                        break
                    self.wfile.write(block)
        except (BrokenPipeError, ConnectionResetError):
            pass


def sniff_audio_container(path):
    """看文件头判断是不是真音频，返回识别出的容器名或 None。

    ★ 为什么光看扩展名不够：上传接口只校验扩展名的话，把任意文件改名成
      `.m4a` 就能塞进来，后面转写阶段才会以更难懂的方式失败。
      这里只读前 16 个字节比对常见容器的魔数，足够拦住"改名混进来"的文件。

    ★ 为什么不用 ffprobe：那要给每次上传起一个子进程，慢且引入外部依赖；
      本项目坚持零第三方依赖。
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    if len(head) < 4:
        return None

    if head[4:8] == b"ftyp":                       # mp4 / m4a
        return "mp4"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:5] == b"#!AMR":
        return "amr"
    if head[:3] == b"ID3":                          # mp3 带 ID3 头
        return "mp3"
    if head[:16] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c":
        return "asf"                                # wma
    if head[0] == 0xFF and (head[1] & 0xF0) == 0xF0:
        return "aac"                                # ADTS
    if head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "mp3"                                # 无 ID3 的帧同步
    return None


def create_unique_file(folder, filename):
    """在 folder 里**独占创建**一个新文件，返回 (路径, 已打开的文件对象)。

    ★ 为什么不能"先判断存在、再打开"：两个并发上传会同时看到同一个名字
      可用，然后互相覆盖 —— 实测就是这么过的（4 个并发只剩 1 个文件）。
      `O_EXCL` 让"检查 + 创建"成为一步原子操作，撞名时 FileExistsError 重试下一个。
    """
    stem, ext = os.path.splitext(filename)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)

    for i in range(0, 1000):
        cand_name = filename if i == 0 else "%s-%d%s" % (stem, i, ext)
        cand = os.path.join(folder, cand_name)
        try:
            fd = os.open(cand, flags)
        except FileExistsError:
            continue
        return cand, os.fdopen(fd, "wb")

    # 极端情况（同名文件上千个）：用随机后缀，仍然独占创建
    while True:
        cand = os.path.join(folder, "%s-%s%s" % (stem, secrets.token_hex(4), ext))
        try:
            fd = os.open(cand, flags)
        except FileExistsError:
            continue
        return cand, os.fdopen(fd, "wb")


def _existing_instance(host, port):
    """端口上是否已经有一个 classnote 在服务？

    ★ 为什么不能靠 bind 失败来判断：http.server.HTTPServer 设了
      allow_reuse_address = 1，而 **Windows 的 SO_REUSEADDR 允许两个进程绑同一端口**
      （Linux 上只影响 TIME_WAIT）。所以第二个实例会静默绑定成功、却收不到连接，
      表现为"点了没反应"。必须主动探活。
    """
    import http.client
    try:
        conn = http.client.HTTPConnection(host, port, timeout=2.0)
        conn.request("GET", "/api/courses")
        resp = conn.getresponse()
        body = resp.read()              # ★ 必须读完整：只读前几千字节会把 JSON 截断，
        conn.close()                    #   解析失败就会误判成"不是 classnote"
        if resp.status != 200:
            return False
        try:
            data = json.loads(body.decode("utf-8", "replace"))
            return isinstance(data.get("courses"), list)
        except ValueError:
            # 解析不了也没关系：只要长得像我们的接口就认
            return b'"courses"' in body and b'"notes"' in body
    except Exception:                       # noqa: BLE001
        return False


def copy_to_clipboard(text):
    """把文本放进剪贴板。

    ★ 安全要求：**不能**用 `shell=True` 加字符串拼接。
      早期版本是 `subprocess.run("echo %s| clip" % text, shell=True)`，
      `text` 一旦能影响 Host 之类的外部输入，`&`、`|`、引号就会被 shell
      当成命令解释 —— 本机命令执行。
      这里改成参数数组 + 标准输入，文本只会作为**数据**穿过管道。
    """
    try:
        subprocess.run(
            ["clip.exe"],
            input=str(text).encode("utf-16-le"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return True
    except Exception:                       # noqa: BLE001
        return False


def _portable_modern_browser():
    """Find Edge when Windows has no usable modern HTTP association."""
    if os.name != "nt" or not os.environ.get("CLASSNOTE_CODE_ROOT"):
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice") as key:
            prog_id = str(winreg.QueryValueEx(key, "ProgId")[0]).lower()
    except OSError:
        prog_id = ""
    if prog_id and not prog_id.startswith("ie."):
        return None
    for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if base:
            candidate = os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
            if os.path.isfile(candidate):
                return candidate
    return None


def open_url(url):
    """用系统默认浏览器打开 URL。

    ★ 只走系统关联（webbrowser），**不要**自己找 chrome.exe / quark.exe 去 Popen。
      实测：程序化拉起的 Chromium 系浏览器在这台机器上会立刻退出
      （退出码 2147483651 / 21），quark / chrome / msedge 一个都起不来。
      而 cmd 的 `start "" <url>` 走的是 Explorer 的 shell 关联，反而可靠 ——
      所以启动器坚持用 .cmd，本函数只作为 `--open` 时的尽力而为。
    """
    ok = False
    browser = _portable_modern_browser()
    if browser:
        try:
            subprocess.Popen([browser, url], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return True
        except OSError:
            pass
    try:
        import webbrowser
        ok = bool(webbrowser.open(url))
    except Exception:                       # noqa: BLE001
        ok = False
    if not ok:
        copy_to_clipboard(url)
    return ok


class _Tee:
    """把输出同时写到控制台和日志文件。

    为什么需要：从快捷方式双击时控制台窗口会随进程退出立刻消失，
    打不开浏览器之类的错误用户根本来不及看。写一份日志就能事后查。
    """

    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            try:
                st.write(s)
                st.flush()
            except Exception:               # noqa: BLE001
                pass

    def flush(self):
        for st in self.streams:
            try:
                st.flush()
            except Exception:               # noqa: BLE001
                pass


def _install_log():
    """把 stdout/stderr 复制一份到日志文件。

    优先写 `webui/logs/last-run.log`（项目目录，任何环境下都可写）；
    写不进去再退回 `%APPDATA%\\classnote\\last-run.log`。
    """
    candidates = [os.path.join(os.environ.get("CLASSNOTE_DATA_ROOT") or HERE,
                               "logs", "last-run.log")]
    if os.environ.get("APPDATA"):
        candidates.append(os.path.join(os.environ["APPDATA"], "classnote", "last-run.log"))

    for path in candidates:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fh = open(path, "w", encoding="utf-8", newline="\n")
            sys.stdout = _Tee(sys.stdout, fh)
            sys.stderr = _Tee(sys.stderr, fh)
            return path
        except Exception:                   # noqa: BLE001
            continue
    return None


def _wait_key(seconds=30):
    """让控制台窗口别一闪而过 —— 双击启动时用户需要看到提示。

    超时就自己关，避免进程一直挂着。
    """
    try:
        print("  （%d 秒后自动关闭，或按回车立即关闭）" % seconds)
        import threading
        import time as _t

        def _bail():
            _t.sleep(seconds)
            os._exit(0)

        threading.Thread(target=_bail, daemon=True).start()
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
    except Exception:                       # noqa: BLE001
        pass


def open_browser_later(url, delay=0.6):
    """稍等一下再打开浏览器（等服务器真正开始监听）。

    ★ 为什么抽成模块级函数而不是写在 main() 里当闭包：
      它跑在后台线程里，一旦抛异常（比如曾经漏了 `import time`
      导致的 NameError）会被线程静默吞掉，表现为
      "窗口一闪 → 浏览器没开"，极难排查。
      抽出来之后测试可以直接同步调用它。
    """
    time.sleep(delay)
    return open_url(url)


def _port_occupied(host, port, timeout=0.5):
    """端口上是否已经有人监听。

    ★ 不能用 bind 失败来判断：http.server 设了 allow_reuse_address=1，
      而 Windows 的 SO_REUSEADDR 允许两个进程绑同一端口，
      第二个实例会静默绑定成功却收不到连接。
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(timeout)
    try:
        return probe.connect_ex((host, port)) == 0
    finally:
        probe.close()


def _check_loopback_host(host):
    """只接受明确支持的本机地址，其他一律拒绝。

    返回 (是否允许, 规范化后的 host)。
    非法时由调用方打印错误并返回非零 —— 必须在创建 HTTP server **之前**做，
    否则端口已经监听、token 已经在页面上，限制就形同虚设。
    """
    value = (host or "").strip().lower()
    if value in LOOPBACK_ONLY_HOSTS:
        return True, value
    return False, value


def main(argv=None):
    ap = argparse.ArgumentParser(description="classnote Web UI")
    ap.add_argument("--root", default=None,
                    help="classnote 项目根目录。省略时按常见布局自动识别，"
                         "识别不出来会明确要求你传这个参数")
    ap.add_argument("--host", default="127.0.0.1", help="默认只监听本机")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = ap.parse_args(argv)

    # ① 先限制监听地址：这一步必须在任何副作用之前
    host_ok, host = _check_loopback_host(args.host)
    if not host_ok:
        print("❌ 只允许监听本机（127.0.0.1 或 localhost），收到：%s" % args.host)
        print("   这个服务是本地-only 的：页面里会带本地令牌，")
        print("   绑定到 0.0.0.0 或局域网地址等于把令牌发给同网段的所有人。")
        print("   要远程访问请另做鉴权方案，本项目暂不支持。")
        return 1
    args.host = host

    root = os.path.abspath(args.root) if args.root else _detect_default_root()
    if root is None:
        print("❌ 没能自动判断 classnote 项目根目录在哪。")
        print("   请显式指定：--root <classnote 项目根目录>")
        print("   例如： python server.py --root ..\\classnote")
        return 1
    # ★ 不能用「有没有 data/」判断项目根：全新 clone 的公开仓库里没有 data/
    #   （那是个人数据），第一次运行之前 data/ 本来也不存在。
    #   判据与 _detect_default_root() 保持一致，否则 README 写的首启命令
    #   （server.py --root ..\classnote）在干净仓库上会直接失败。
    if not _looks_like_project_root(root):
        print("❌ 这个目录看起来不是 classnote 项目根：%s" % root)
        print("   需要有 src/summarize.py 或 courses.example.yaml（data/ 可以还没有）。")
        return 1

    Handler.root = root
    url = "http://%s:%d/" % (args.host, args.port)

    # 已安装的 GPU 运行包（G2 Addon）把运行库目录登记给运行期探测：
    # 仅补位，不改写 courses.yaml 的默认设备。
    try:
        _gpu_addon().activate(root)
    except Exception as exc:                        # noqa: BLE001
        print("⚠️  GPU 运行包探测失败（不影响 CPU 使用）：%s" % exc)

    # 初始化任务系统：加载历史状态、启动唯一的串行 worker。
    # 历史里 running/queued 的任务会被标成 interrupted（**不会自动重跑**）。
    try:
        _jobs().init(root)
        _jobs().cleanup_expired(root)
        with _TRASH_LOCK:
            cleanup_trash(root)
    except Exception as exc:                        # noqa: BLE001
        print("⚠️  任务系统初始化失败（界面浏览仍可用）：%s" % exc)

    # ---- 本地信任边界 ----
    # 每次启动生成一个随机 token：只活在本进程内存 + 本进程返回的页面里。
    # 不写文件、不打印、不放进 URL —— 日志和环境变量都可能被别人看到。
    Handler.token = secrets.token_urlsafe(24)
    allowed = {"%s:%d" % (args.host, args.port)}
    if args.host in ("127.0.0.1", "localhost"):
        allowed.update({
            "127.0.0.1:%d" % args.port,
            "localhost:%d" % args.port,
            "[::1]:%d" % args.port,
        })
    Handler.allowed_hosts = frozenset(h.lower() for h in allowed)

    # ① 已经有一个 classnote 在跑？自己开浏览器，然后退出。
    #    ★ 由**本进程**打开，不要委托给运行中的实例：
    #      运行中的实例可能来自受限环境（例如 agent 沙箱里起的），
    #      而浏览器在那种环境里起不来（Chrome 需要命名管道做 IPC）。
    #      双击启动的这个进程反而在正常桌面环境里，能成功。
    if _existing_instance(args.host, args.port):
        print("classnote Web UI 已经在运行：%s" % url)
        if args.open:
            ok = open_url(url)
            print("  已打开：%s" % url if ok else
                  "  浏览器没弹出来，地址已复制到剪贴板：%s" % url)
        else:
            print("  请手动访问：%s" % url)
        _wait_key(20)
        return 0

    # ② 端口被别的程序占着
    if _port_occupied(args.host, args.port):
        print("❌ 端口 %d 被其它程序占用了（不是 classnote）。" % args.port)
        print("   换个端口：--port 8800")
        return 1

    try:
        httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        print("❌ 绑定端口失败：%s" % exc)
        return 1
    print("classnote Web UI")
    print("  项目根 : %s" % root)
    print("  地址   : %s" % url)
    print("  只读   : 浏览不会改任何文件；处理新录音会真的跑流水线")
    print("  停止   : Ctrl+C 或直接关掉这个窗口")
    print("")

    if args.open:
        threading.Thread(target=open_browser_later, args=(url,),
                         daemon=True).start()
    else:
        print("  浏览器没自动打开的话，请手动访问：%s" % url)
        print("")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    _LOG_PATH = _install_log()
    try:
        _code = main()
    finally:
        if _LOG_PATH:
            try:
                sys.stdout.streams[0].write("\n[日志] %s\n" % _LOG_PATH)
                sys.stdout.streams[0].flush()
            except Exception:               # noqa: BLE001
                pass
    sys.exit(_code)
