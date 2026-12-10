# -*- coding: utf-8 -*-
"""模块 5：任务导出、技术日志与错误友好提示的测试。

覆盖范围
--------
1. `GET /api/jobs/<id>/export`
   * 只把白名单键（note / transcript / srt / json / summary）登记的文件打进
     ZIP；音频、日志等非白名单路径即使登记在 outputs 里也**绝不进包**；
   * outputs 里用 `..` 穿越或项目外绝对路径登记的文件被跳过（不报 500）；
     全部输出都无效时返回 409；
   * ZIP 里有「任务信息.json」清单，条目名是约定的中文名，用 zipfile 读回验证；
   * 8 MiB 内存阈值：检查 SpooledTemporaryFile 的 max_size 参数，并用一个小
     阈值强制走"转临时磁盘文件"的回退分支（不真的造 8 MiB+ 的假文件）。
2. `GET /api/jobs/<id>/log`
   * 只返回末尾最多 512 KiB；小文件原样返回；
   * 响应头 `Cache-Control: no-store`；
   * 日志不存在 404，日志路径越界（相对穿越 / 项目外绝对路径）400。
3. `index.html` 内嵌的 `explainTaskError()`（本文件找到的实际函数名）
   对磁盘不足、模型未下载、Windows 文件占用（WinError 32）、FFmpeg 缺失、
   DeepSeek 认证 / 余额 / 限流、CUDA 配置等文本都能给出友好说明。
   测试从 `index.html` 抽出该函数源码并解析出它的匹配规则；若本机有 node，
   还会真正执行这段 JS 与解析结果交叉验证。
4. 权限：按现有安全模型（见 `test_security.py`），token 只保护**写接口**；
   这两个 GET 接口无 token 应可读，但坏 Host / 跨站 Origin 仍返回 403。

测试方式与替身说明
------------------
* 用 `live` 夹具起真实 HTTP 服务（真实 `server.Handler`、真实 Host/Origin/token
  校验），请求走 `http.client`；导出/日志的路径检查、ZIP 拼装、响应头、流式
  发送都是被测的真实代码。
* 唯一替身是 `server._jobs`：换成只实现 `status()` 的假任务表。原因有两个：
  造一个真实的 done 任务要跑 GPU 和付费 API；直接往全局 `jobs._JOBS` 塞记录
  又会污染其它测试文件的模块级状态。假任务表返回的字段与
  `jobs._snapshot()` 的公开契约一致（见 test_jobs_partial.py 的同款说明）。
* 不联网、不启动 GPU、不读真实用户数据；所有文件都建在 pytest 临时目录
  （tmp_path 及其父目录）里——项目根之外的文件也只是临时目录中的假文件。
* 发现的实现问题只写进最终报告，本文件不改任何实现代码。
"""
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

import pytest

import jobs
from http_helpers import host_header

TESTS_DIR = Path(__file__).resolve().parent
WEBUI = TESTS_DIR.parent
INDEX_HTML = WEBUI / "index.html"

LOG_LIMIT = 512 * 1024
SPOOL_LIMIT = 8 * 1024 * 1024

# 与 server.py 里 export 分支的 allowed 字典保持同一份"真名"。
EXPORT_LABELS = {
    "note": "结果/笔记.md",
    "transcript": "结果/转写稿.txt",
    "srt": "结果/字幕.srt",
    "json": "结果/时间戳.json",
    "summary": "结果/AI总结.md",
}
MANIFEST_NAME = "任务信息.json"


# ---------------------------------------------------------------------------
# 测试替身：只实现 status() 的假任务表
# ---------------------------------------------------------------------------

class _FakeJobRegistry:
    """替代 `jobs` 模块，只提供导出/日志接口用到的 `status()`。

    `status()` 的返回值按 `jobs._snapshot()` 的公开字段构造，键名和前端实际
    拿到的完全一致，避免测试因为少一个键而"看起来通过、线上却 KeyError"。
    """

    def __init__(self):
        self._jobs = {}

    def register(self, job):
        self._jobs[job["id"]] = job

    def status(self, job_id):
        if job_id not in self._jobs:
            raise KeyError(job_id)
        return self._jobs[job_id]

    def list_jobs(self, limit=20):
        return list(self._jobs.values())[:int(limit)]

    def cleanup_expired(self, root):
        return None


@pytest.fixture
def fake_jobs(server, monkeypatch):
    """把 server.Handler 用的任务表换成假替身（理由见模块 docstring）。"""
    registry = _FakeJobRegistry()
    monkeypatch.setattr(server, "_jobs", lambda: registry)
    return registry


def _make_job(job_id, outputs=None, log_file="", state="done", **overrides):
    """构造一个与 jobs.status() 输出同形的任务状态字典。"""
    job = {
        "id": job_id,
        "state": state,
        "step": "",
        "stepIndex": 5 if state == "done" else 0,
        "stepTotal": 5,
        "message": "完成" if state == "done" else "",
        "audio": "课堂录音.m4a",
        "courseId": "demo",
        "courseName": "演示课程",
        "elapsedSec": 12.5,
        "logFile": log_file,
        "outputs": dict(outputs) if outputs else {},
        "error": "",
        "startedAt": "2026-01-01 00:00:00",
        "endedAt": "2026-01-01 00:12:30",
        "language": "zh",
        "partial": False,
        "cancelRequested": False,
        "audioInfo": {"volumeDb": -21.5, "duration": "1:02:03",
                      "sampleRate": "48000", "normalized": False},
        "kind": "standalone",
        "aiSummary": True,
        "expiresAt": "2026-01-31 00:00:00",
        "downloads": {"audio": ""},
        "model": "small",
    }
    job.update(overrides)
    return job


# ---------------------------------------------------------------------------
# HTTP / 文件小工具
# ---------------------------------------------------------------------------

def _http(port, method, path, headers=None, body=b""):
    """发一个原始请求，返回 (status, 小写响应头字典, body)。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for key, value in (headers or {}).items():
            conn.putheader(key, value)
        if body:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body:
            conn.send(body)
        response = conn.getresponse()
        data = response.read()
        return (response.status,
                {k.lower(): v for k, v in response.getheaders()},
                data)
    finally:
        conn.close()


def _get(port, path, extra_headers=None):
    headers = host_header(port)
    headers.update(extra_headers or {})
    return _http(port, "GET", path, headers)


def _job_url(job_id, action):
    return "/api/jobs/%s/%s" % (job_id, action)


def _write(root, rel, data):
    """在假项目根下写文件（rel 用 POSIX 风格相对路径，与任务记录一致）。"""
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _json_payload(body):
    return json.loads(body.decode("utf-8"))


def _zip_names_and_contents(body):
    """把 ZIP 响应读成 (namelist, {name: bytes})，读回失败会直接抛错。"""
    with zipfile.ZipFile(io.BytesIO(body)) as bundle:
        return bundle.namelist(), {name: bundle.read(name) for name in bundle.namelist()}


def _outside_file(tmp_path, name, data):
    """在"项目根之外"造一个真实文件，用来证明越界检查不是靠文件不存在。"""
    path = tmp_path / "outside" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _rel_from_root(root, path):
    """把项目根之外的绝对路径写成相对项目根的登记串（含 `..`）。"""
    return os.path.relpath(str(path), str(root)).replace(os.sep, "/")


# ===========================================================================
# 一、导出白名单：只有 5 个键登记的文件进 ZIP，音频/日志/密钥绝不进包
# ===========================================================================

def test_export_zip_contains_only_whitelisted_outputs(live, fake_jobs):
    """5 个白名单键各放一份内容；outputs 里混入的 audio/log/apiKey 路径不得进包。

    音频/日志/密钥文件在磁盘上**真实存在**，这样"没进包"只能是被白名单挡掉，
    而不是因为文件不存在被跳过——两种原因必须区分开。
    """
    root = Path(live["root"])
    job_id = "job-export-all"
    expected = {
        "note": ("results/%s/笔记.md" % job_id, "# 课堂笔记\n第一行\n".encode("utf-8")),
        "transcript": ("results/%s/录音.txt" % job_id, "转写稿正文\n".encode("utf-8")),
        "srt": ("results/%s/录音.srt" % job_id, "1\n00:00:00,000 --> 00:00:02,000\n你好\n".encode("utf-8")),
        "json": ("results/%s/录音.json" % job_id,
                 '[{"start": 0.0, "text": "你好"}]'.encode("utf-8")),
        "summary": ("results/%s/summary.md" % job_id, "## AI 总结\n".encode("utf-8")),
    }
    outputs = {}
    for key, (rel, data) in expected.items():
        _write(root, rel, data)
        outputs[key] = rel

    audio_rel = ".cache/standalone/%s/audio/课堂录音.m4a" % job_id
    log_rel = ".cache/standalone/%s/task.log" % job_id
    api_key_rel = ".env"
    _write(root, audio_rel, b"AUDIO-PRIVATE-CONTENT")
    _write(root, log_rel, b"LOG-PRIVATE-CONTENT")
    _write(root, api_key_rel, b"DEEPSEEK_API_KEY=sk-should-never-leak")
    outputs.update({"audio": audio_rel, "log": log_rel, "apiKey": api_key_rel})

    fake_jobs.register(_make_job(job_id, outputs=outputs, log_file=log_rel))

    status, headers, body = _get(live["port"], _job_url(job_id, "export"))
    assert status == 200, "导出应返回 200，实际 %s：%r" % (status, body[:300])
    assert headers["content-type"] == "application/zip"
    assert headers["cache-control"] == "no-store"
    assert int(headers["content-length"]) == len(body), "Content-Length 必须等于实际字节数"

    disposition = headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert "filename*=UTF-8''" in disposition, "中文文件名必须按 RFC 5987 编码"
    assert disposition.endswith(".zip"), "下载文件名应以 .zip 结尾：%r" % disposition
    assert job_id in disposition

    names, contents = _zip_names_and_contents(body)
    expected_names = [EXPORT_LABELS[key] for key in ("note", "transcript", "srt", "json", "summary")]
    assert names == expected_names + [MANIFEST_NAME], \
        "ZIP 条目应恰好是 5 个白名单文件 + 清单，实际 %r" % (names,)
    for key, (rel, data) in expected.items():
        assert contents[EXPORT_LABELS[key]] == data, "%s 的内容应与源文件一致" % key

    # 白名单之外的 audio/log/密钥内容都不得出现在包里。
    joined = b"\n".join(contents.values())
    assert b"AUDIO-PRIVATE-CONTENT" not in joined, "原音频内容泄露进 ZIP 了"
    assert b"LOG-PRIVATE-CONTENT" not in joined, "技术日志内容泄露进 ZIP 了"
    assert b"sk-should-never-leak" not in joined, "API 密钥泄露进 ZIP 了"
    assert not any("课堂录音.m4a" in name or "task.log" in name for name in names), \
        "音频/日志文件名不应出现在 ZIP 条目里：%r" % (names,)

    manifest = json.loads(contents[MANIFEST_NAME].decode("utf-8"))
    assert manifest["taskId"] == job_id
    assert manifest["state"] == "done"
    assert manifest["audioName"] == "课堂录音.m4a"
    assert manifest["course"] == "演示课程"
    assert manifest["model"] == "small"
    assert manifest["language"] == "zh"
    assert manifest["files"] == ["笔记.md", "转写稿.txt", "字幕.srt", "时间戳.json", "AI总结.md"]
    assert "不包含原始音频或技术日志" in manifest["note"]


@pytest.mark.parametrize("key", ["note", "transcript", "srt", "json", "summary"])
def test_export_each_whitelisted_key_is_included(live, fake_jobs, key):
    """5 个白名单键逐个验证：登记了哪个，ZIP 里就必须有哪个（不多不少）。"""
    root = Path(live["root"])
    job_id = "job-export-%s" % key
    rel = "results/%s/%s.bin" % (job_id, key)
    data = ("内容-%s" % key).encode("utf-8")
    _write(root, rel, data)
    fake_jobs.register(_make_job(job_id, outputs={key: rel}))

    status, headers, body = _get(live["port"], _job_url(job_id, "export"))
    assert status == 200
    assert headers["cache-control"] == "no-store"
    names, contents = _zip_names_and_contents(body)
    assert names == [EXPORT_LABELS[key], MANIFEST_NAME]
    assert contents[EXPORT_LABELS[key]] == data
    manifest = json.loads(contents[MANIFEST_NAME].decode("utf-8"))
    assert manifest["files"] == [EXPORT_LABELS[key].split("/", 1)[1]]


def test_export_zip_entry_names_are_utf8_flagged(live, fake_jobs):
    """中文条目名必须带 UTF-8 标志位，否则第三方解压工具会显示乱码。"""
    root = Path(live["root"])
    job_id = "job-export-utf8"
    _write(root, "results/utf8/笔记.md", b"note")
    fake_jobs.register(_make_job(job_id, outputs={"note": "results/utf8/笔记.md"}))

    status, _, body = _get(live["port"], _job_url(job_id, "export"))
    assert status == 200
    with zipfile.ZipFile(io.BytesIO(body)) as bundle:
        for info in bundle.infolist():
            assert info.flag_bits & 0x800, "条目名 %r 没有 UTF-8 标志位" % info.filename


def test_export_skips_registered_but_missing_files(live, fake_jobs):
    """登记了但文件不存在的输出被跳过，其余有效输出照常导出（不 500）。"""
    root = Path(live["root"])
    job_id = "job-export-missing"
    _write(root, "results/missing/字幕.srt", b"valid srt")
    fake_jobs.register(_make_job(job_id, outputs={
        "srt": "results/missing/字幕.srt",
        "json": "results/missing/不存在.json",
        "note": "results/missing/不存在.md",
    }))

    status, _, body = _get(live["port"], _job_url(job_id, "export"))
    assert status == 200
    names, contents = _zip_names_and_contents(body)
    assert names == ["结果/字幕.srt", MANIFEST_NAME]
    manifest = json.loads(contents[MANIFEST_NAME].decode("utf-8"))
    assert manifest["files"] == ["字幕.srt"]


# ===========================================================================
# 二、路径逃逸：跳过、不 500；全部无效时 409
# ===========================================================================

def test_export_skips_escaping_outputs(live, fake_jobs, tmp_path):
    """`..` 穿越和项目外绝对路径都要被 realpath+commonpath 挡掉。

    被挡掉的文件在磁盘上真实存在（内容带标记），这样能同时证明：
    返回 200（不是 500）、有效输出照常导出、越界文件既没进 ZIP 也没泄露内容。
    """
    root = Path(live["root"])
    job_id = "job-export-escape"

    # 有效输出
    _write(root, "results/escape/笔记.md", "# 合法笔记\n".encode("utf-8"))
    # 1) 相对路径穿越（../outside/...）
    outside1 = _outside_file(tmp_path, "穿越-1.md", b"SECRET-TRAVERSAL-1")
    # 2) 明确以 ../../ 开头的登记（相对项目根往上两级）
    deep = Path(tmp_path).parent / ("outside-deep-%s.md" % job_id)
    deep.write_bytes(b"SECRET-TRAVERSAL-2")
    try:
        outside2 = _outside_file(tmp_path, "绝对路径.md", b"SECRET-ABSOLUTE")
        outputs = {
            "note": "results/escape/笔记.md",
            "summary": _rel_from_root(root, outside1),
            "transcript": "../../" + deep.name,
            "srt": str(outside2),
        }
        fake_jobs.register(_make_job(job_id, outputs=outputs))

        status, headers, body = _get(live["port"], _job_url(job_id, "export"))
        assert status == 200, "单个越界输出不应让整个导出失败（实际 %s）" % status
        assert headers["cache-control"] == "no-store"
        names, contents = _zip_names_and_contents(body)
        assert names == ["结果/笔记.md", MANIFEST_NAME], \
            "越界输出应被跳过，实际条目 %r" % (names,)
        joined = b"\n".join(contents.values())
        for marker in (b"SECRET-TRAVERSAL-1", b"SECRET-TRAVERSAL-2", b"SECRET-ABSOLUTE"):
            assert marker not in joined, "越界文件内容泄露进 ZIP 了：%r" % marker
        manifest = json.loads(contents[MANIFEST_NAME].decode("utf-8"))
        assert manifest["files"] == ["笔记.md"]
    finally:
        deep.unlink(missing_ok=True)


@pytest.mark.parametrize("mode", ["traversal", "dotdot", "absolute", "missing", "empty"])
def test_export_all_outputs_invalid_returns_409(live, fake_jobs, tmp_path, mode):
    """全部输出都无效时返回 409（不是 500），错误文案明确说"没有可导出的结果"。

    这是实施记录里没有写死的分支；实际实现返回 409 + JSON 错误，
    本用例按实际行为断言（报告里也会记录这个返回码）。
    """
    root = Path(live["root"])
    job_id = "job-export-empty-%s" % mode
    outputs = {}
    deep = None
    if mode == "traversal":
        outside = _outside_file(tmp_path, "越界.md", b"secret")
        outputs = {"note": _rel_from_root(root, outside)}
    elif mode == "dotdot":
        deep = Path(tmp_path).parent / ("outside-output-%s.md" % job_id)
        deep.write_bytes(b"secret")
        outputs = {"note": "../../" + deep.name}
    elif mode == "absolute":
        outside = _outside_file(tmp_path, "绝对.md", b"secret")
        outputs = {"note": str(outside), "summary": "Q:\\nope\\x.md"}
    elif mode == "missing":
        outputs = {"note": "results/none/不存在.md"}
    fake_jobs.register(_make_job(job_id, outputs=outputs))

    try:
        status, headers, body = _get(live["port"], _job_url(job_id, "export"))
    finally:
        if deep is not None:
            deep.unlink(missing_ok=True)
    assert status == 409, "全部输出无效应返回 409，实际 %s：%r" % (status, body[:300])
    assert headers["content-type"].startswith("application/json")
    assert headers["cache-control"] == "no-store"
    assert b"Traceback" not in body
    payload = _json_payload(body)
    assert payload["error"] == "任务还没有可导出的结果"


def test_export_unknown_job_returns_404(live, fake_jobs):
    """不存在的任务 → 404（jobs.status() 抛 KeyError 被路由层翻译）。"""
    status, headers, body = _get(live["port"], _job_url("job-not-exist", "export"))
    assert status == 404
    assert headers["cache-control"] == "no-store"
    assert "没有这个任务" in _json_payload(body)["error"]


def test_export_symlink_escape_is_skipped(live, fake_jobs, tmp_path):
    """项目根内的符号链接指向根外文件时也必须被跳过（realpath 检查）。"""
    root = Path(live["root"])
    job_id = "job-export-symlink"
    outside = _outside_file(tmp_path, "符号链接目标.md", b"SECRET-SYMLINK")
    link = root / "results" / "symlink" / "link.md"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(str(outside), str(link))
    except (OSError, NotImplementedError):
        pytest.skip("当前 Windows 环境不允许创建符号链接，跳过该用例")

    fake_jobs.register(_make_job(job_id, outputs={"note": "results/symlink/link.md"}))
    status, _, body = _get(live["port"], _job_url(job_id, "export"))
    assert status == 409, "符号链接指向根外时应视为无效输出（实际 %s）" % status
    assert b"SECRET-SYMLINK" not in body


# ===========================================================================
# 三、8 MiB 内存阈值：只检查参数 / 小阈值强制走磁盘回退，不造大文件
# ===========================================================================

def test_export_spool_threshold_is_8_mib(live, fake_jobs, monkeypatch):
    """ZIP 归档器必须配置 8 MiB 阈值 + w+b 模式；小包应留在内存。"""
    root = Path(live["root"])
    job_id = "job-spool-memory"
    _write(root, "results/spool/笔记.md", b"note")
    fake_jobs.register(_make_job(job_id, outputs={"note": "results/spool/笔记.md"}))

    calls = []
    real_spooled = tempfile.SpooledTemporaryFile

    def factory(*args, **kwargs):
        instance = real_spooled(*args, **kwargs)
        calls.append({"args": args, "kwargs": kwargs, "instance": instance})
        return instance

    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", factory)

    status, _, body = _get(live["port"], _job_url(job_id, "export"))
    assert status == 200
    assert len(calls) == 1, "导出应恰好创建一个 SpooledTemporaryFile，实际 %d" % len(calls)
    assert calls[0]["kwargs"].get("max_size") == SPOOL_LIMIT, \
        "内存阈值应是 8 MiB，实际 %r" % (calls[0]["kwargs"].get("max_size"),)
    assert calls[0]["kwargs"].get("mode") == "w+b"
    assert calls[0]["instance"]._rolled is False, "小于阈值的 ZIP 不应落临时磁盘文件"

    names, contents = _zip_names_and_contents(body)
    assert names == ["结果/笔记.md", MANIFEST_NAME]
    assert contents["结果/笔记.md"] == b"note"


def test_export_rolls_to_disk_when_threshold_exceeded(live, fake_jobs, monkeypatch):
    """把阈值临时改成极小值，确定性地走到"转临时磁盘文件"的回退分支。

    真实 8 MiB 分支不应靠造 8 MiB+ 测试文件来覆盖（慢且占磁盘），
    这里只改 `SpooledTemporaryFile` 的 max_size，被测代码本身不动。
    """
    root = Path(live["root"])
    job_id = "job-spool-disk"
    _write(root, "results/spool/笔记.md", b"note-content\n" * 400)
    fake_jobs.register(_make_job(job_id, outputs={"note": "results/spool/笔记.md"}))

    created = []
    real_spooled = tempfile.SpooledTemporaryFile

    def factory(*args, **kwargs):
        kwargs = dict(kwargs)
        kwargs["max_size"] = 64                 # 64 字节，必触发回退
        instance = real_spooled(*args, **kwargs)
        created.append(instance)
        return instance

    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", factory)

    status, _, body = _get(live["port"], _job_url(job_id, "export"))
    assert status == 200
    assert len(created) == 1
    assert created[0]._rolled is True, "超过 max_size 后 SpooledTemporaryFile 应已转磁盘"

    names, contents = _zip_names_and_contents(body)
    assert names == ["结果/笔记.md", MANIFEST_NAME]
    assert contents["结果/笔记.md"] == b"note-content\n" * 400


# ===========================================================================
# 四、日志接口：末尾 512 KiB、no-store、404、越界 400
# ===========================================================================

def test_log_returns_only_last_512_kib(live, fake_jobs):
    """大于 512 KiB 的日志只返回末尾 512 KiB，且必须正好是文件尾部。"""
    root = Path(live["root"])
    job_id = "job-log-big"
    head = b"HEAD-ONLY-AT-START\n"
    tail = b"TAIL-MARKER-END\n"
    data = head + b"A" * (600 * 1024) + tail
    rel = "logs/%s/task.log" % job_id
    _write(root, rel, data)
    fake_jobs.register(_make_job(job_id, log_file=rel))

    status, headers, body = _get(live["port"], _job_url(job_id, "log"))
    assert status == 200
    assert headers["cache-control"] == "no-store"
    assert headers["content-type"].startswith("text/plain")
    assert int(headers["content-length"]) == len(body)
    assert len(body) == LOG_LIMIT, "只应返回末尾 512 KiB，实际 %d 字节" % len(body)
    assert body == data[-LOG_LIMIT:], "返回内容必须是文件最后 512 KiB"
    assert body.endswith(tail)
    assert b"HEAD-ONLY-AT-START" not in body


def test_log_small_file_is_returned_whole(live, fake_jobs):
    text = "第一行：开始\n中间一行\n最后一行：结束\n"
    data = text.encode("utf-8")
    root = Path(live["root"])
    job_id = "job-log-small"
    rel = "logs/%s/task.log" % job_id
    _write(root, rel, data)
    fake_jobs.register(_make_job(job_id, log_file=rel))

    status, headers, body = _get(live["port"], _job_url(job_id, "log"))
    assert status == 200
    assert headers["cache-control"] == "no-store"
    assert body == data
    assert body.decode("utf-8") == text


@pytest.mark.parametrize("mode", ["missing", "empty", "directory"])
def test_log_missing_returns_404(live, fake_jobs, mode):
    """日志不存在 / 未登记 / 指向目录 → 404，且响应同样不可缓存。"""
    root = Path(live["root"])
    job_id = "job-log-%s" % mode
    if mode == "missing":
        log_file = "logs/%s/不存在.log" % job_id
    elif mode == "empty":
        log_file = ""
    else:
        log_file = "logs/%s" % job_id
        (root / log_file).mkdir(parents=True, exist_ok=True)
    fake_jobs.register(_make_job(job_id, log_file=log_file))

    status, headers, body = _get(live["port"], _job_url(job_id, "log"))
    assert status == 404, "日志不可读应返回 404，实际 %s：%r" % (status, body[:200])
    assert headers["cache-control"] == "no-store"
    assert "任务日志不存在或已清理" in _json_payload(body)["error"]


def test_log_unknown_job_returns_404(live, fake_jobs):
    status, headers, body = _get(live["port"], _job_url("job-log-unknown", "log"))
    assert status == 404
    assert headers["cache-control"] == "no-store"
    assert "没有这个任务" in _json_payload(body)["error"]


@pytest.mark.parametrize("mode", ["traversal", "dotdot", "absolute", "cross-drive"])
def test_log_path_escape_returns_400(live, fake_jobs, tmp_path, mode):
    """日志路径越界（相对穿越 / ../../ / 项目外绝对路径）→ 400，不是 200/500。"""
    root = Path(live["root"])
    job_id = "job-log-escape-%s" % mode
    outside = _outside_file(tmp_path, "日志-%s.log" % mode, b"SECRET-LOG")
    deep = None
    if mode == "traversal":
        log_file = _rel_from_root(root, outside)
    elif mode == "dotdot":
        deep = Path(tmp_path).parent / ("outside-log-%s.log" % job_id)
        deep.write_bytes(b"SECRET-LOG-2")
        log_file = "../../" + deep.name
    elif mode == "absolute":
        log_file = str(outside)
    else:
        if os.name != "nt":
            pytest.skip("跨盘符路径只在 Windows 上有意义")
        log_file = "Q:\\nope\\x.log"
    fake_jobs.register(_make_job(job_id, log_file=log_file))

    try:
        status, headers, body = _get(live["port"], _job_url(job_id, "log"))
    finally:
        if deep is not None:
            deep.unlink(missing_ok=True)
    assert status == 400, "日志路径越界应返回 400，实际 %s：%r" % (status, body[:200])
    assert headers["cache-control"] == "no-store"
    assert _json_payload(body)["error"] == "任务日志路径无效"
    assert b"SECRET-LOG" not in body


def test_log_symlink_escape_returns_400(live, fake_jobs, tmp_path):
    """根内符号链接指向根外日志时，realpath 检查后必须 400。"""
    root = Path(live["root"])
    job_id = "job-log-symlink"
    outside = _outside_file(tmp_path, "日志-链接目标.log", b"SECRET-LOG-LINK")
    link = root / "logs" / "symlink" / "task.log"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(str(outside), str(link))
    except (OSError, NotImplementedError):
        pytest.skip("当前 Windows 环境不允许创建符号链接，跳过该用例")
    fake_jobs.register(_make_job(job_id, log_file="logs/symlink/task.log"))

    status, _, body = _get(live["port"], _job_url(job_id, "log"))
    assert status == 400
    assert "任务日志路径无效" in _json_payload(body)["error"]
    assert b"SECRET-LOG-LINK" not in body


# ===========================================================================
# 五、权限：GET 接口无 token 可读，但仍受 Host/Origin 防护
# ===========================================================================

def test_get_endpoints_are_readable_without_token(live, fake_jobs):
    """现有安全模型里 token 只保护写接口；这两个 GET 接口无 token 也应可用。

    与 test_security.py 的威胁模型一致：GET 只做 Host/Origin 校验，
    因为响应读不到（CORS 挡着），token 的意义在写操作。
    """
    root = Path(live["root"])
    job_id = "job-perm"
    _write(root, "results/perm/笔记.md", b"note")
    log_rel = "logs/perm/task.log"
    _write(root, log_rel, "日志\n".encode("utf-8"))
    fake_jobs.register(_make_job(job_id, outputs={"note": "results/perm/笔记.md"},
                                 log_file=log_rel))

    # 完全不带 token 头
    status, _, body = _get(live["port"], _job_url(job_id, "export"))
    assert status == 200, "无 token 的 GET 导出应可用（实际 %s）" % status
    assert b"PK" == body[:2]

    # 带一个错误 token 也不影响 GET（token 校验只挂在 do_POST 上）
    status, _, body = _get(live["port"], _job_url(job_id, "log"),
                           {"X-Classnote-Token": "wrong-token"})
    assert status == 200, "GET 不校验 token（实际 %s）" % status
    assert body == "日志\n".encode("utf-8")


@pytest.mark.parametrize("action", ["export", "log"])
@pytest.mark.parametrize("mode", ["bad-host", "cross-origin"])
def test_get_endpoints_still_reject_bad_host_and_cross_site(live, fake_jobs, action, mode):
    """导出的隐私数据不能只靠"只监听 127.0.0.1"保护：坏 Host / 跨站仍要 403。"""
    root = Path(live["root"])
    job_id = "job-guard"
    _write(root, "results/guard/笔记.md", b"note")
    log_rel = "logs/guard/task.log"
    _write(root, log_rel, "日志\n".encode("utf-8"))
    fake_jobs.register(_make_job(job_id, outputs={"note": "results/guard/笔记.md"},
                                 log_file=log_rel))

    if mode == "bad-host":
        headers = {"Host": "evil.example.com:%d" % live["port"]}
    else:
        headers = host_header(live["port"])
        headers["Origin"] = "http://evil.example.com"
    status, _, body = _http(live["port"], "GET", _job_url(job_id, action), headers)
    assert status == 403, "%s/%s 应被 403 拒绝，实际 %s" % (action, mode, status)
    payload = _json_payload(body)
    expected_error = "非法 Host" if mode == "bad-host" else "拒绝跨站请求"
    assert expected_error in payload["error"], \
        "403 文案应说明原因，实际 %r" % payload.get("error")


# ===========================================================================
# 六、错误友好化：实际函数是 index.html 里的 explainTaskError()
# ===========================================================================

def _extract_js_function(html, name):
    """从 HTML 里按花括号配对抽出内嵌 JS 函数源码。"""
    marker = "function %s(" % name
    start = html.find(marker)
    assert start >= 0, "index.html 里找不到 %s（函数改名/删除了？）" % name
    depth = 0
    quote = None
    index = start
    while index < len(html):
        char = html[index]
        if quote is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in ("'", '"', "`"):
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return html[start:index + 1]
        index += 1
    raise AssertionError("%s 的函数体花括号不配对" % name)


_RULE_RE = re.compile(r"if\s*\((?P<cond>.+?)\)\s*return\s*'(?P<hint>[^']*)';",
                      re.DOTALL)
_INCLUDES_RE = re.compile(r"e\.includes\('([^']*)'\)")


def _load_error_rules():
    """把 explainTaskError 解析成 [(小写匹配词元组, 友好说明), ...]。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    source = _extract_js_function(html, "explainTaskError")
    rules = []
    for match in _RULE_RE.finditer(source):
        condition = match.group("cond")
        tokens = _INCLUDES_RE.findall(condition)
        assert tokens, "explainTaskError 的条件解析失败：%r" % condition
        # 条件必须是若干 e.includes('...') 用 || 连起来的纯结构；
        # 把每个 includes 调用替换成 X 后应只剩 X || X || X。
        skeleton = re.sub(r"e\.includes\('[^']*'\)", "X", condition)
        assert re.fullmatch(r"\s*X(\s*\|\|\s*X)*\s*", skeleton), \
            "explainTaskError 用了测试不认识的匹配写法：%r" % condition
        rules.append((tuple(tokens), match.group("hint")))
    assert len(rules) >= 8, "友好提示规则少于预期（只解析到 %d 条）" % len(rules)
    assert re.search(r"return\s*'';\s*\}\s*$", source), \
        "缺少『不匹配时返回空串』的兜底分支"
    return tuple(rules)


@pytest.fixture(scope="module")
def error_rules():
    return _load_error_rules()


def _explain(message, rules):
    """在 Python 里复刻 explainTaskError 的匹配语义：
    `String(message||'').toLowerCase()` 后按顺序做 `includes`。"""
    lowered = (message or "").lower()
    for tokens, hint in rules:
        if any(token in lowered for token in tokens):
            return hint
    return ""


# 真实失败文案样例：前两条是"不匹配"的反例，中间 8 条对应实施记录点名的各类。
_HINT_TEXT_CASES = [
    ("empty-input", "", ""),
    ("unknown", "任务失败：未知原因", ""),
    ("disk", "磁盘空间不足：当前可用 1.2 GB，建议至少保留 5.0 GB 后再处理。",
     ("释放", "空间")),
    ("model", "Whisper 模型 large-v3 尚未完整下载。请先运行 download_model.py --model large-v3",
     ("模型", "下载")),
    ("winerror32", "[WinError 32] The process cannot access the file because it is being used by another process",
     ("播放器", "占用")),
    ("ffmpeg", "未找到 FFmpeg（转写需要它）", ("FFmpeg", "FFMPEG_DIR")),
    ("deepseek-401", "HTTP 401 Unauthorized: invalid api key", ("API Key", "有效")),
    ("deepseek-402", "HTTP 402 Payment Required: Insufficient Balance", ("余额", "用量")),
    ("deepseek-429", "HTTP 429 Too Many Requests: rate limit", ("限流", "等待")),
    ("cuda", "CUDA out of memory (cudnn)", ("device", "cpu")),
]


@pytest.mark.parametrize("case_id, text, expected_keywords",
                         _HINT_TEXT_CASES, ids=[case[0] for case in _HINT_TEXT_CASES])
def test_explain_task_error_matches_common_failure_texts(error_rules, case_id,
                                                         text, expected_keywords):
    """explainTaskError 的规则表：常见失败文本 → 非空友好说明（关键词对得上）。"""
    hint = _explain(text, error_rules)
    if not expected_keywords:
        assert hint == "", "不该给无关文案硬套建议：%r -> %r" % (text, hint)
        return
    assert hint, "文案 %r 没有命中任何友好提示" % text
    for keyword in expected_keywords:
        assert keyword in hint, "提示 %r 里缺少关键词 %r" % (hint, keyword)


def _winerror32():
    """构造带 WinError 32 文本的异常（等同于 Windows 上文件被占用时的 str）。"""
    return OSError(32, "The process cannot access the file because it is being used by another process",
                   None, 32)


# 任务失败时真正会写进 job.error 的文本（经 jobs._describe_error 得到）。
_JOB_ERROR_CASES = [
    ("disk-low", lambda: jobs.DiskSpaceLow(
        "磁盘空间不足：当前可用 1.2 GB，建议至少保留 5.0 GB 后再处理。"), ("释放",)),
    ("model-missing", lambda: RuntimeError(
        "Whisper 模型 large-v3 尚未完整下载。请先运行 .venv/Scripts/python.exe "
        "src/download_model.py --model large-v3"), ("模型", "下载")),
    ("winerror32", _winerror32, ("播放器", "占用")),
    ("ffmpeg", lambda: RuntimeError("未找到 FFmpeg（转写需要它）：请安装后重试"),
     ("FFmpeg", "FFMPEG_DIR")),
    ("deepseek-401", lambda: RuntimeError("API Key 未通过认证（HTTP 401）"), ("API Key", "有效")),
    ("deepseek-402", lambda: RuntimeError("Insufficient Balance（HTTP 402）"), ("余额",)),
    ("deepseek-429", lambda: RuntimeError("请求频率受限，请稍后重试（HTTP 429）"),
     ("限流", "等待")),
    ("cuda", lambda: RuntimeError("CUDA 初始化失败：未检测到 NVIDIA GPU"), ("device", "cpu")),
]


@pytest.mark.parametrize("case_id, make_exc, expected_keywords",
                         _JOB_ERROR_CASES, ids=[case[0] for case in _JOB_ERROR_CASES])
def test_describe_error_text_still_matches_frontend_hint(error_rules, case_id,
                                                         make_exc, expected_keywords):
    """jobs._describe_error() 生成的展示文本必须仍能被前端友好提示匹配到。

    这是前后端之间的隐式契约：后端可以把异常折成一句中文/英文错误，
    但别把前端规则依赖的关键信息（"磁盘空间不足"、"WinError 32"、"HTTP 401"...）
    弄丢，否则界面上就只剩原始错误、没有下一步建议。
    """
    described = jobs._describe_error(make_exc())
    assert described and isinstance(described, str)
    hint = _explain(described, error_rules)
    assert hint, "job.error 文本 %r 没有命中友好提示" % described
    for keyword in expected_keywords:
        assert keyword in hint, "提示 %r 里缺少关键词 %r" % (hint, keyword)


def test_generic_child_process_failure_has_no_hint(error_rules):
    """记录现状：子进程失败被折成"转写失败（返回码 N）"后没有任何友好提示。

    这类文本会出现在 job.error 里（例如 FFmpeg 缺失、CUDA 配置错误、DeepSeek
    401/402/429 都是子进程报错），但具体原因只写进了技术日志。本用例把这一
    现状钉住，报告里会作为"友好提示可达性"的问题记录。
    """
    generic = "转写失败（返回码 1），详见 .cache/standalone/abc/task.log"
    assert _explain(generic, error_rules) == ""


# ---- 可选：真正执行 index.html 里的 JS（有 node 时才跑）-------------------

_NODE = shutil.which("node")

_NODE_DRIVER = """\
const fs = require("fs");
const payload = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const fn = eval("(" + payload.func + ")");
process.stdout.write(JSON.stringify(payload.cases.map(fn)));
"""


@pytest.mark.skipif(_NODE is None, reason="本机没有 node，跳过真实 JS 行为交叉验证")
def test_explain_task_error_matches_in_real_javascript(tmp_path, error_rules):
    """把抽取出的函数源码交给 node 真正执行，验证 Python 解析出的规则没走样。

    node 不存在时跳过（与 test_markdown_security.py 的约定一致：缺 node 不是失败）。
    子进程只读 index.html 附近的源码、读写 tmp_path 下的文件，不联网。
    """
    source = _extract_js_function(INDEX_HTML.read_text(encoding="utf-8"),
                                  "explainTaskError")
    cases = [text for _, text, _ in _HINT_TEXT_CASES]
    cases += [jobs._describe_error(make_exc()) for _, make_exc, _ in _JOB_ERROR_CASES]

    payload = tmp_path / "explain-task-error-payload.json"
    payload.write_text(json.dumps({"func": source, "cases": cases},
                                  ensure_ascii=False), encoding="utf-8")
    driver = tmp_path / "run-explain-task-error.js"
    driver.write_text(_NODE_DRIVER, encoding="utf-8")
    result_path = tmp_path / "explain-task-error-result.json"
    stderr_path = tmp_path / "explain-task-error-stderr.txt"

    with open(result_path, "wb") as out, open(stderr_path, "wb") as err:
        proc = subprocess.run(
            [_NODE, str(driver), str(payload)],
            stdout=out, stderr=err, timeout=120, cwd=str(WEBUI),
        )

    assert proc.returncode == 0, "node 执行失败：\n%s" % (
        stderr_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    actual = json.loads(result_path.read_text(encoding="utf-8"))
    expected = [_explain(text, error_rules) for text in cases]
    assert actual == expected, "真实 JS 与解析出的规则不一致"
    for (case_id, _text, keywords), hint in zip(_HINT_TEXT_CASES, actual):
        if keywords:
            assert hint, "真实 JS 对 %s 也没给出提示" % case_id
