# -*- coding: utf-8 -*-
"""B 阶段子审发现的问题的回归测试。

这些缺陷不在"功能实施记录"的正常契约里，是 5 个模块各写探针时实测出来的边界。
每条用例对应一个已修复的真实缺陷，防止以后改回去：

    P0 数据安全
      1. cleanup_expired 不校验任务目录归属 → 可能递归删除项目外目录
      2. delete_job 只校验"在项目根内" → 可能删掉 <root>/data（笔记/音频/转写）
      3. 任务目录已不存在时，过期记录永远清不掉（删除还会 500）
      4. 孤儿目录扫描只按 mtime → 可能删掉正在运行的任务目录
    P1 功能失效
      5. frontmatter 的列表形式「来源」被丢掉 → 多来源笔记永不关联
      6. 非 ASCII token 头让 compare_digest 抛 TypeError → 连接重置而非 403
      7. 日志接口按字节截断会切坏 UTF-8、且响应可超过 512 KiB
    P2 状态语义
      8. 自定义模型路径的任务重试必失败
      9. interrupted 任务 cancel() 返回 True、页面永远"取消中"
     10. 子进程失败只留笼统文案 → 友好提示不触发（日志尾巴补进 error）
"""
import datetime
import io
import os
import threading
import time

import pytest

from http_helpers import host_header, json_post_headers, raw_request


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def jobs_mod():
    import jobs
    return jobs


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    (root / "data" / "示例课" / "notes").mkdir(parents=True)
    (root / "prompts" / "courses").mkdir(parents=True)
    (root / "logs").mkdir(parents=True)
    (root / ".cache" / "standalone").mkdir(parents=True)
    return root


@pytest.fixture
def clean_jobs(jobs_mod, project):
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    saved = (jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED)
    jobs_mod._STATE_ROOT = str(project)
    jobs_mod._STATE_LOADED = False
    try:
        yield
    finally:
        with jobs_mod._LOCK:
            jobs_mod._JOBS.clear()
        jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED = saved


def make_record(jobs_mod, project, job_id, *, state="done", task_dir="",
                expires_in_days=None, model=None, kind="standalone"):
    now = datetime.datetime.now()
    expires = ""
    if expires_in_days is not None:
        expires = (now + datetime.timedelta(days=expires_in_days)).isoformat()
    return {
        "id": job_id,
        "state": state,
        "step": "",
        "stepIndex": 0,
        "message": "",
        "audio": "a.m4a",
        "courseId": "",
        "courseName": "",
        "logFile": "logs/webui-%s.log" % job_id,
        "outputs": {},
        "error": "",
        "startedAt": "",
        "endedAt": "",
        "_kind": kind,
        "_root": str(project),
        "_logAbs": str(project / "logs" / ("webui-%s.log" % job_id)),
        "_taskDir": task_dir,
        "_created": time.time(),
        "_expiresAt": expires,
        "_cancel": threading.Event(),
        "_proc": None,
        "_model": model,
        "_language": "zh",
        "_audioPath": str(project / "a.m4a"),
        "_aiSummary": False,
        "_partial": False,
    }


# ---------------------------------------------------------------------------
# P0：任务目录归属校验
# ---------------------------------------------------------------------------

def test_task_dir_owned_only_accepts_the_jobs_own_dir(jobs_mod, project):
    """只有 <root>/.cache/standalone/<id> 才算"这个任务自己的目录"。"""
    own = project / ".cache" / "standalone" / "job-1"
    own.mkdir(parents=True)
    assert jobs_mod._task_dir_owned(str(project), "job-1", str(own)) is True

    # 同目录但 id 不匹配：不是它的
    assert jobs_mod._task_dir_owned(str(project), "job-2", str(own)) is False
    # 项目根内的关键数据目录：绝不能当成任务目录
    assert jobs_mod._task_dir_owned(str(project), "job-1", str(project / "data")) is False
    # 项目外
    assert jobs_mod._task_dir_owned(str(project), "job-1", str(project.parent / "outside")) is False
    # 空值
    assert jobs_mod._task_dir_owned(str(project), "job-1", "") is False


def test_task_dir_owned_rejects_symlink(jobs_mod, project, tmp_path):
    """符号链接不能绕过归属校验（链接名看起来在 .cache 里，实际指向别处）。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    link = project / ".cache" / "standalone" / "job-link"
    try:
        os.symlink(str(outside), str(link), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("本机不允许创建符号链接")
    assert jobs_mod._task_dir_owned(str(project), "job-link", str(link)) is False


def test_cleanup_expired_never_deletes_foreign_task_dir(jobs_mod, project,
                                                        clean_jobs, tmp_path):
    """状态文件里的 _taskDir 指向项目外时：文件不删，但记录要清掉。

    这是最危险的一条：未校验的 rmtree 会递归删除项目外任意目录。
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "重要文件.txt"
    victim.write_text("不能被删", encoding="utf-8")

    record = make_record(jobs_mod, project, "job-foreign", state="done",
                         task_dir=str(outside), expires_in_days=-1)
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-foreign"] = record

    jobs_mod.cleanup_expired(str(project))

    assert victim.read_text(encoding="utf-8") == "不能被删", "项目外文件被误删"
    assert outside.is_dir(), "项目外目录被误删"
    with jobs_mod._LOCK:
        assert "job-foreign" not in jobs_mod._JOBS, "记录应该被清掉（否则永远滞留）"


def test_cleanup_expired_never_deletes_data_dir(jobs_mod, project, clean_jobs):
    """_taskDir 被篡改成 <root>/data 时，课程笔记必须原样保留。"""
    note = project / "data" / "示例课" / "notes" / "第1讲.md"
    note.write_text("# 笔记\n", encoding="utf-8")

    record = make_record(jobs_mod, project, "job-evil", state="done",
                         task_dir=str(project / "data"), expires_in_days=-1)
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-evil"] = record

    jobs_mod.cleanup_expired(str(project))

    assert note.read_text(encoding="utf-8") == "# 笔记\n", "课程笔记被误删"
    assert (project / "data" / "示例课" / "notes").is_dir()


def test_delete_job_refuses_to_delete_data_dir(jobs_mod, project, clean_jobs):
    """delete_job 同样只认任务自己的目录。"""
    note = project / "data" / "示例课" / "notes" / "第1讲.md"
    note.write_text("# 笔记\n", encoding="utf-8")
    record = make_record(jobs_mod, project, "job-evil2", state="done",
                         task_dir=str(project / "data"))
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-evil2"] = record

    assert jobs_mod.delete_job("job-evil2") is False
    assert note.read_text(encoding="utf-8") == "# 笔记\n"
    with jobs_mod._LOCK:
        assert "job-evil2" in jobs_mod._JOBS, "拒绝删除时不该把记录弄丢"


def test_delete_job_succeeds_when_task_dir_already_missing(jobs_mod, project,
                                                           clean_jobs):
    """任务目录已被手工清掉时，删除记录应当成功，而不是抛 FileNotFoundError。"""
    missing = project / ".cache" / "standalone" / "job-gone"
    record = make_record(jobs_mod, project, "job-gone", state="done",
                         task_dir=str(missing))
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-gone"] = record

    assert jobs_mod.delete_job("job-gone") is True
    with jobs_mod._LOCK:
        assert "job-gone" not in jobs_mod._JOBS


def test_cleanup_expired_clears_record_when_dir_missing(jobs_mod, project,
                                                        clean_jobs):
    """任务目录不存在时，过期记录也要能清掉（原来永远滞留）。"""
    missing = project / ".cache" / "standalone" / "job-missing"
    record = make_record(jobs_mod, project, "job-missing", state="done",
                         task_dir=str(missing), expires_in_days=-1)
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-missing"] = record

    jobs_mod.cleanup_expired(str(project))

    with jobs_mod._LOCK:
        assert "job-missing" not in jobs_mod._JOBS


def test_orphan_scan_skips_running_task_dir(jobs_mod, project, clean_jobs):
    """正在运行的任务目录不能被"孤儿扫描"按 mtime 删掉。"""
    running_dir = project / ".cache" / "standalone" / "job-running"
    running_dir.mkdir(parents=True)
    old = time.time() - 40 * 86400
    os.utime(str(running_dir), (old, old))

    record = make_record(jobs_mod, project, "job-running", state="running",
                         task_dir=str(running_dir), expires_in_days=30)
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-running"] = record

    jobs_mod.cleanup_expired(str(project))

    assert running_dir.is_dir(), "正在运行的任务目录被误删"


# ---------------------------------------------------------------------------
# P2：重试 / 取消语义
# ---------------------------------------------------------------------------

def test_retry_with_custom_model_path_does_not_fail(jobs_mod, project,
                                                    clean_jobs, monkeypatch):
    """courses.yaml 里写路径形式的自定义模型时，重试不应被"不在支持列表"拒绝。"""
    captured = {}

    def fake_submit_standalone(root, audio_path, language, ai_summary, model):
        captured["model"] = model
        return "new-job-id"

    monkeypatch.setattr(jobs_mod, "submit_standalone", fake_submit_standalone)
    record = make_record(jobs_mod, project, "job-custom", state="failed",
                         model="models/faster-whisper-custom")
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-custom"] = record

    assert jobs_mod.retry_job("job-custom") == "new-job-id"
    assert captured["model"] is None, "路径形式不该作为显式 model 传回去"


def test_retry_keeps_builtin_model(jobs_mod, project, clean_jobs, monkeypatch):
    """内建模型 id 仍然要保留在重试里（别把上面的修复做过头）。"""
    captured = {}

    def fake_submit_standalone(root, audio_path, language, ai_summary, model):
        captured["model"] = model
        return "new"

    monkeypatch.setattr(jobs_mod, "submit_standalone", fake_submit_standalone)
    record = make_record(jobs_mod, project, "job-builtin", state="failed",
                         model="large-v3")
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-builtin"] = record

    assert jobs_mod.retry_job("job-builtin") == "new"
    assert captured["model"] == "large-v3"


def test_cancel_interrupted_returns_false(jobs_mod, project, clean_jobs):
    """interrupted 是终态：受理取消没有意义，返回 True 会让页面永远"取消中"。"""
    record = make_record(jobs_mod, project, "job-int", state="interrupted")
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-int"] = record

    assert jobs_mod.cancel("job-int") is False
    with jobs_mod._LOCK:
        assert jobs_mod._JOBS["job-int"]["message"] == "", "不该改成'正在取消…'"


# ---------------------------------------------------------------------------
# P2：子进程失败的日志尾巴
# ---------------------------------------------------------------------------

def test_log_tail_hint_extracts_real_reason(jobs_mod, project):
    """日志尾巴要能带出真正的原因，供前端 explainTaskError 命中关键词。"""
    log = project / "logs" / "child.log"
    log.write_text("加载模型…\n"
                   "Traceback (most recent call last):\n"
                   "RuntimeError: Library cublas64_12.dll is not found\n",
                   encoding="utf-8")
    hint = jobs_mod._log_tail_hint(str(log))
    assert "cublas64_12.dll" in hint
    assert len(hint) <= 600, "提示要短，不能把整段日志塞进错误信息"


def test_log_tail_hint_tolerates_missing_file(jobs_mod, tmp_path):
    assert jobs_mod._log_tail_hint(str(tmp_path / "nope.log")) == ""


# ---------------------------------------------------------------------------
# P1：frontmatter 列表 / token / 日志截断（HTTP 层）
# ---------------------------------------------------------------------------

def test_frontmatter_parses_block_list_sources(server):
    """`来源:` + 缩进列表 必须解析成列表（多段录音合并的笔记就是这个格式）。

    回归：原来先记空字符串，列表项被 setdefault 全部丢弃 →
    _source_names() 返回 []，多来源笔记永远关联不到源文件。
    """
    text = (
        "---\n"
        "课程: 示例课\n"
        "来源:\n"
        "  - 第1讲.txt\n"
        "  - 第2讲.txt\n"
        "---\n"
        "正文\n"
    )
    meta, body = server.read_frontmatter(text)
    assert meta.get("来源") == ["第1讲.txt", "第2讲.txt"]
    assert server._source_names(meta) == ["第1讲.txt", "第2讲.txt"]
    assert body.strip() == "正文"


def test_token_guard_rejects_non_ascii_header_with_403(server, live):
    """非 ASCII 的 token 头必须得到 403，而不是让 compare_digest 抛 TypeError。

    回归：`X-Classnote-Token: "\\xe9"` 会让 secrets.compare_digest(str) 抛
    TypeError；守卫在 do_POST 的 try 之外 → 客户端只看到连接被重置。
    """
    headers = json_post_headers(live["port"], token="\xe9")
    status, body = raw_request(live["port"], "POST", "/api/settings/api-key",
                               headers, body=b"{}")
    assert status == 403
    assert b"token" in body.lower() or "令牌".encode("utf-8") in body


def test_restore_name_conflict_returns_409(server, live, monkeypatch):
    """恢复笔记撞上同名文件时返回 409，而不是 500「服务器内部错误」。

    回归：restore_trash_note 抛的是 FileExistsError，而 do_POST 的异常映射
    只有 FileNotFoundError/KeyError/ValueError/DiskSpaceLow，于是落到兜底
    Exception → 500。这里直接替换实现函数来验证**映射**本身。
    """
    def boom(root, item_id):
        raise FileExistsError("原位置已存在同名笔记；请先改名或移走它")

    monkeypatch.setattr(server, "restore_trash_note", boom)
    headers = json_post_headers(live["port"], token=live["token"])
    status, body = raw_request(live["port"], "POST", "/api/trash/abc/restore",
                               headers, body=b"{}")
    assert status == 409
    assert "同名笔记".encode("utf-8") in body


def test_log_endpoint_caps_body_and_keeps_valid_utf8(server, live, monkeypatch):
    """日志接口最多返回 512 KiB，且不能因为截断把多字节字符切成乱码。"""
    root = live["root"]
    log_rel = "logs/webui-big.log"
    log_path = root / log_rel
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # 约 1.2 MB，且截断点附近全是三字节字符
    log_path.write_text("y" * 100 + "中" * 400000, encoding="utf-8")

    class _FakeJobs:
        @staticmethod
        def status(job_id):
            if job_id != "job-big-log":
                raise KeyError(job_id)
            return {"logFile": log_rel}

    monkeypatch.setattr(server, "_jobs", lambda: _FakeJobs)

    status, body = raw_request(live["port"], "GET", "/api/jobs/job-big-log/log",
                               host_header(live["port"]))
    assert status == 200
    assert len(body) <= 512 * 1024, "响应超过 512 KiB 上限：%d" % len(body)
    text = body.decode("utf-8")           # 严格解码：非法 UTF-8 会抛错
    assert "\ufffd" not in text, "截断切坏了 UTF-8，出现替换字符"
    assert text.endswith("中"), "尾部内容应保留"
