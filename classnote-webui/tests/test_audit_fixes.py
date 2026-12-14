# -*- coding: utf-8 -*-
"""审计（2026-12-14，Antigravity/Gemini 只读审计）问题的回归测试。

对应《classnote-审计问题总结.md》的 11 条：

    P0-1  _safe_job_id 放行空白 → Windows 尾随空格使 _task_dir_owned 匹配整个父目录
    P0-2  _task_dir_owned / 课程产物 / 孤儿扫描 不检查 NTFS Junction（islink 对 Junction=False）
    P1-3  /api/jobs/<id>/download 用 abspath（跟随链接）且相对 root 会 500
    P2-4  delete_job 先删记录再删文件 → 失败/并发持久化会丢记录
    P2-5  _prune_locked 忽略 interrupted、standalone 挤占课程任务历史
    P2-6  queued 任务取消后 cancelRequested 仍 False
    P1-7  /api/jobs/<id>/log 可被篡改的 logFile 用来读 .env / courses.yaml
    P1-8  回收站同 stem 多音频时引用保护漏判（在库笔记引用 stem 但音频被删）
    P2-9  interrupted 缺 _ended → elapsedSec 持续增长；standalone 缺 _updated
    P3-10 前端 refreshCourseJobs 的 r.ok / 轮询续约 / 完成刷新 / 未知 key 转义
    P1-11 连接测试对 127.1 / 0x7f000001 等非规范 IP 字面量不设防
"""
import datetime
import io
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from http_helpers import host_header, json_post_headers, json_body, raw_request

WEBUI = Path(__file__).resolve().parent.parent
CLASSNOTE = WEBUI.parent / "classnote"


# ---------------------------------------------------------------------------
# 夹具与小工具
# ---------------------------------------------------------------------------

@pytest.fixture
def jobs_mod():
    import jobs
    return jobs


def _seed_project(root):
    root = Path(os.path.abspath(str(root)))
    for sub in ("data/演示课/notes", "audio/演示课", "transcripts/演示课",
                "logs", ".cache/standalone", ".cache/audio/webui",
                ".cache/uploads", "src", "prompts/courses"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    real = CLASSNOTE / "src" / "summarize.py"
    dst = root / "src" / "summarize.py"
    if real.is_file():
        shutil.copy2(str(real), str(dst))
    (root / "courses.yaml").write_text(
        "defaults:\n  language: zh\ncourses:\n  - id: demo\n"
        "    data_dir: 演示课\n    name: 演示课\n    category: school\n"
        "    language: zh\n", encoding="utf-8")
    return root


@pytest.fixture
def project(tmp_path):
    return _seed_project(tmp_path / "classnote")


@pytest.fixture
def clean(jobs_mod, project, monkeypatch):
    """jobs 全局状态指向假项目根；mock 模型/磁盘预检。"""
    monkeypatch.setattr(jobs_mod, "_model_complete", lambda *a, **k: True)
    monkeypatch.setattr(jobs_mod, "_check_disk_space", lambda *a, **k: None)
    saved = (jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED)
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_ROOT = str(project)
    jobs_mod._STATE_LOADED = False
    try:
        yield
    finally:
        _drain_queue(jobs_mod)
        with jobs_mod._LOCK:
            jobs_mod._JOBS.clear()
        jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED = saved


def _drain_queue(jobs_mod):
    while True:
        try:
            jobs_mod._QUEUE.get_nowait()
            jobs_mod._QUEUE.task_done()
        except Exception:
            return


def _make_record(jobs_mod, root, job_id, *, state="done", kind="course",
                 expires_in_days=30, task_dir="", **extra):
    now = datetime.datetime.now()
    rec = {
        "id": job_id, "state": state, "step": "", "stepIndex": 0,
        "message": "", "audio": "第一讲.m4a", "courseId": "demo",
        "courseName": "演示课", "logFile": "logs/webui-%s.log" % job_id,
        "outputs": {}, "error": "", "startedAt": "", "endedAt": "",
        "_root": str(root), "_logAbs": os.path.join(str(root), "logs", "webui-%s.log" % job_id),
        "_created": time.time(), "_started": None, "_ended": None,
        "_cancel": threading.Event(), "_proc": None,
        "_language": "zh", "_model": "large-v3", "_partial": False,
        "_kind": kind, "_aiSummary": False,
        "_expiresAt": ("" if expires_in_days is None else
                       (now + datetime.timedelta(days=expires_in_days)).isoformat(timespec="seconds")),
        "_taskDir": task_dir, "_audioRel": "", "_updated": time.time(),
        "_crafted": True,
    }
    rec.update(extra)
    return rec


def _put(jobs_mod, record):
    with jobs_mod._LOCK:
        jobs_mod._JOBS[record["id"]] = record


def _state_of(jobs_mod, job_id):
    with jobs_mod._LOCK:
        return jobs_mod._JOBS.get(job_id)


def _make_junction(link, target):
    """建 NTFS 目录联接（普通用户可建）。失败返回 False。"""
    os.makedirs(os.path.dirname(os.path.abspath(link)), exist_ok=True)
    r = subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                       capture_output=True)
    return r.returncode == 0


def _remove_junction(link):
    if os.path.isdir(link):
        subprocess.run(["cmd", "/c", "rmdir", link], capture_output=True)


# ---------------------------------------------------------------------------
# P0-1：空白 job_id / 严格白名单
# ---------------------------------------------------------------------------

def test_safe_job_id_is_strict_whitelist(jobs_mod):
    """id 必须是字母数字开头、只含字母数字/_/-，≤128 字符。"""
    for bad in [" ", ". ", "\t", "job ", " job", "..", "../evil", "a/b", "a\\b",
                "C:x", "", None, "job.", "   ", "job\n"]:
        assert jobs_mod._safe_job_id(bad) is False, "不该放行 %r" % (bad,)
    for ok in ["job-20261201-190500-ab12", "job-old", "job_1", "A",
               "x" * 128]:
        assert jobs_mod._safe_job_id(ok) is True, "不该拒绝 %r" % (ok,)
    assert jobs_mod._safe_job_id("x" * 129) is False


def test_whitespace_job_id_cannot_rmtree_standalone_parent(jobs_mod, clean,
                                                           project):
    """id=" " 时 Windows 尾随空格会解析到 .cache/standalone 本身 —— 必须拒绝。

    回归：旧 `_safe_job_id` 放行空白；`_task_dir_owned(root, " ",
    <root>/.cache/standalone)` 返回 True → 清理/删除会把整个 standalone 目录
    （所有独立任务）rmtree 掉。
    """
    real = project / ".cache" / "standalone" / "job-real"
    real.mkdir(parents=True)
    victim = real / "keep.m4a"
    victim.write_bytes(b"audio")
    parent = project / ".cache" / "standalone"
    assert jobs_mod._task_dir_owned(str(project), " ", str(parent)) is False
    assert jobs_mod._task_dir_owned(str(project), " ", str(real)) is False

    rec = _make_record(jobs_mod, project, "x", kind="standalone",
                       task_dir=str(parent), expires_in_days=-1)
    rec["id"] = " "
    with jobs_mod._LOCK:
        jobs_mod._JOBS[" "] = rec
    jobs_mod.cleanup_expired(str(project))
    assert victim.is_file(), "整个 standalone 目录被删了（空白 id 漏洞）"
    assert real.is_dir()


# ---------------------------------------------------------------------------
# P0-2：NTFS Junction 不能绕过归属校验
# ---------------------------------------------------------------------------

def test_junction_standalone_dir_is_not_owned(jobs_mod, clean, project,
                                              tmp_path):
    """`.cache/standalone/<id>` 被换成指向 data/ 的 Junction 时，不能判成"自己的目录"。"""
    data_dir = project / "data"
    note = data_dir / "演示课" / "notes" / "x.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("keep", encoding="utf-8")
    link = project / ".cache" / "standalone" / "job-junc"
    try:
        if not _make_junction(str(link), str(data_dir)):
            pytest.skip("本环境不能创建 NTFS Junction")
        assert jobs_mod._task_dir_owned(str(project), "job-junc", str(data_dir)) is False
        rec = _make_record(jobs_mod, project, "job-junc", kind="standalone",
                           task_dir=str(data_dir), expires_in_days=-1)
        _put(jobs_mod, rec)
        jobs_mod.cleanup_expired(str(project))
        assert note.read_text(encoding="utf-8") == "keep", "Junction 指向的 data/ 被清理器删了"
        assert data_dir.is_dir()
    finally:
        _remove_junction(str(link))


def test_course_workdir_junction_is_refused(jobs_mod, clean, project):
    """`.cache/audio/webui/<id>` 被换成指向 data/ 的 Junction 时不能删。"""
    data_dir = project / "data"
    note = data_dir / "演示课" / "notes" / "x.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("keep", encoding="utf-8")
    link = project / ".cache" / "audio" / "webui" / "job-j2"
    try:
        if not _make_junction(str(link), str(data_dir)):
            pytest.skip("本环境不能创建 NTFS Junction")
        rec = _make_record(jobs_mod, project, "job-j2")
        _put(jobs_mod, rec)
        assert jobs_mod.delete_job("job-j2") is False, "Junction 挡路时删除应拒绝"
        assert note.is_file(), "data/ 被误删"
        assert _state_of(jobs_mod, "job-j2") is not None
    finally:
        _remove_junction(str(link))


def test_orphan_scan_skips_junction_parent(jobs_mod, clean, project):
    """`.cache/standalone` 本身是 Junction 时，孤儿扫描不能跟进目标目录。"""
    target = project / "data" / "sweep-target"
    target.mkdir(parents=True)
    junk = target / "oldjunk"
    junk.mkdir()
    (junk / "x.m4a").write_bytes(b"x")
    old = time.time() - 40 * 86400
    os.utime(str(junk), (old, old))
    parent = project / ".cache" / "standalone"
    try:
        shutil.rmtree(str(parent), ignore_errors=True)
        if not _make_junction(str(parent), str(target)):
            pytest.skip("本环境不能创建 NTFS Junction")
        jobs_mod.cleanup_expired(str(project))
        assert junk.is_dir(), "顺着 Junction 把 data/ 里的目录当孤儿删了"
        assert (junk / "x.m4a").is_file()
    finally:
        _remove_junction(str(parent))


# ---------------------------------------------------------------------------
# P1-3：/download 的 realpath 与相对 root
# ---------------------------------------------------------------------------

@pytest.fixture
def live(server, tmp_path):
    """轻量本地 HTTP 服务（带 token），根目录含 data/logs。"""
    import threading as _th
    root = tmp_path / "classnote"
    (root / "data").mkdir(parents=True)
    (root / "logs").mkdir(parents=True)
    (root / ".cache" / "standalone").mkdir(parents=True)
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    token = "unit-test-token-not-secret"
    saved = (server.Handler.root, server.Handler.token, server.Handler.allowed_hosts)
    server.Handler.root = str(root)
    server.Handler.token = token
    server.Handler.allowed_hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port}
    th = _th.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        yield {"port": port, "token": token, "root": root}
    finally:
        httpd.shutdown()
        httpd.server_close()
        (server.Handler.root, server.Handler.token,
         server.Handler.allowed_hosts) = saved


def _fake_jobs_for(server, monkeypatch, job):
    class _J:
        @staticmethod
        def status(jid):
            if jid != job["id"]:
                raise KeyError(jid)
            return job

    monkeypatch.setattr(server, "_jobs", lambda: _J)


def test_download_rejects_junction_escape(server, live, monkeypatch, tmp_path):
    """输出路径经 Junction 指向项目外：/download 必须 400（旧 abspath 会 200 泄漏）。"""
    root = live["root"]
    outside = tmp_path / "outside-secret"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")
    link = root / "data" / "linkdir"
    try:
        if not _make_junction(str(link), str(outside)):
            pytest.skip("本环境不能创建 NTFS Junction")
        _fake_jobs_for(server, monkeypatch, {
            "id": "job-dl", "outputs": {"transcript": "data/linkdir/secret.txt"},
            "downloads": {}})
        st, body = raw_request(live["port"], "GET",
                               "/api/jobs/job-dl/download?file=transcript",
                               host_header(live["port"]))
        assert st == 400, "Junction 逃逸没被拦住：%s %r" % (st, body[:80])
        assert b"TOP-SECRET" not in body
    finally:
        _remove_junction(str(link))


def test_download_works_with_relative_root(server, live, monkeypatch):
    """Handler.root 为相对路径时，/download 不能因 commonpath 混用相对/绝对而 500。"""
    root = live["root"]
    (root / "data" / "ok.txt").write_text("hello", encoding="utf-8")
    _fake_jobs_for(server, monkeypatch, {
        "id": "job-rel", "outputs": {"transcript": "data/ok.txt"}, "downloads": {}})
    # 切到根目录的上一级，让 "classnote" 这个相对 root 能解析回 root
    monkeypatch.chdir(str(root.parent))
    monkeypatch.setattr(server.Handler, "root", "classnote")
    st, body = raw_request(live["port"], "GET",
                           "/api/jobs/job-rel/download?file=transcript",
                           host_header(live["port"]))
    assert st == 200, "相对 root 下 /download 失败：%s %r" % (st, body[:80])
    assert body == b"hello"


# ---------------------------------------------------------------------------
# P1-7：/log 只认 logs/ 与 .cache/standalone/
# ---------------------------------------------------------------------------

def test_log_rejects_files_outside_log_dirs(server, live, monkeypatch):
    """篡改 logFile 指向 .env / courses.yaml 时，/log 必须 400 且不泄露内容。"""
    root = live["root"]
    (root / ".env").write_text("DEEPSEEK_API_KEY=sk-should-not-leak", encoding="utf-8")
    (root / "courses.yaml").write_text("defaults: {}\ncourses: []\n", encoding="utf-8")
    (root / "logs" / "webui-ok.log").write_text("legit log", encoding="utf-8")

    for logfile, expect_leak in [(".env", b"sk-should-not-leak"),
                                 ("courses.yaml", b"defaults"),]:
        _fake_jobs_for(server, monkeypatch,
                       {"id": "job-x", "logFile": logfile})
        st, body = raw_request(live["port"], "GET", "/api/jobs/job-x/log",
                               host_header(live["port"]))
        assert st == 400, "%s 应被拒绝，实际 %s" % (logfile, st)
        assert expect_leak not in body

    # 正常日志仍然能读
    _fake_jobs_for(server, monkeypatch,
                   {"id": "job-ok", "logFile": "logs/webui-ok.log"})
    st, body = raw_request(live["port"], "GET", "/api/jobs/job-ok/log",
                           host_header(live["port"]))
    assert st == 200
    assert body == b"legit log"


# ---------------------------------------------------------------------------
# P1-8：回收站同 stem 多音频的引用保护
# ---------------------------------------------------------------------------

def test_trash_delete_protects_audio_of_referenced_stem(server, tmp_path):
    """在库笔记引用了同 stem 转写稿时，即使 audio/ 下有同名多音频，音频也不能删。

    回归：旧 `_active_source_paths` 只收集 `_linked_source_files` 的结果；
    该函数在"同 stem 音频有 2 个"时不关联任何音频 → 旧回收站项目登记的
    lec1.m4a 被当成无人引用而删除。
    """
    root = _seed_project(tmp_path / "proj")
    root = Path(root)
    (root / "transcripts" / "演示课" / "第1讲.txt").write_text("转写", encoding="utf-8")
    audio_dir = root / "audio" / "演示课"
    (audio_dir / "第1讲.m4a").write_bytes(b"m4a")
    (root / "data" / "演示课" / "notes" / "第1讲_笔记.md").write_text(
        "---\n课程: 演示课\n来源: 第1讲.txt\n---\n\n正文\n", encoding="utf-8")

    item = server.trash_note(str(root), "演示课", "第1讲_笔记.md")
    item_id = item["id"]
    full_item = [x for x in server.list_trash(str(root)) if x["id"] == item_id][0]
    assert any(os.path.basename(x["path"]) == "第1讲.m4a"
               for x in full_item.get("linkedFiles", [])), "前提：移入时应登记了唯一的 m4a"

    # 之后：又出现同名不同扩展名的音频 + 另一篇在库笔记引用了同 stem
    (audio_dir / "第1讲.mp3").write_bytes(b"mp3")
    (root / "data" / "演示课" / "notes" / "另一篇_笔记.md").write_text(
        "---\n课程: 演示课\n来源: 第1讲.txt\n---\n\n正文\n", encoding="utf-8")

    server.permanently_delete_trash_note(str(root), item_id)

    assert (audio_dir / "第1讲.m4a").is_file(), "被在库笔记引用的同 stem 音频被误删"
    assert (audio_dir / "第1讲.mp3").is_file()
    assert (root / "transcripts" / "演示课" / "第1讲.txt").is_file()
    assert (root / "data" / "演示课" / "notes" / "另一篇_笔记.md").is_file()


# ---------------------------------------------------------------------------
# P2-6：queued 任务的 cancelRequested
# ---------------------------------------------------------------------------

def test_queued_cancel_requested_true(jobs_mod, clean, project):
    """排队中取消后 cancelRequested 应为 True（前端才能显示"取消中…"）。"""
    rec = _make_record(jobs_mod, project, "job-q", state="queued")
    _put(jobs_mod, rec)
    assert jobs_mod.status("job-q")["cancelRequested"] is False
    assert jobs_mod.cancel("job-q") is True
    snap = jobs_mod.status("job-q")
    assert snap["state"] == "queued"
    assert snap["cancelRequested"] is True, "queued 被取消后应显示取消已受理"

    run = _make_record(jobs_mod, project, "job-r2", state="running")
    _put(jobs_mod, run)
    assert jobs_mod.cancel("job-r2") is True
    assert jobs_mod.status("job-r2")["cancelRequested"] is True

    done = _make_record(jobs_mod, project, "job-d2", state="done")
    _put(jobs_mod, done)
    assert jobs_mod.status("job-d2")["cancelRequested"] is False


# ---------------------------------------------------------------------------
# P2-5：_prune_locked 按 kind 限额 + interrupted 可淘汰
# ---------------------------------------------------------------------------

def test_prune_is_per_kind_and_prunes_interrupted(jobs_mod, clean, project):
    """standalone 不能挤掉课程历史；interrupted 必须能被淘汰。"""
    # 55 个 standalone 终态 + 3 个课程终态
    for i in range(55):
        _put(jobs_mod, _make_record(jobs_mod, project, "s-%03d" % i,
                                    kind="standalone"))
    for i in range(3):
        _put(jobs_mod, _make_record(jobs_mod, project, "c-%03d" % i))
    with jobs_mod._LOCK:
        jobs_mod._prune_locked()
    kinds = {}
    for rec in jobs_mod._JOBS.values():
        kinds[rec.get("_kind", "course")] = kinds.get(rec.get("_kind", "course"), 0) + 1
    assert kinds.get("standalone") == jobs_mod.MAX_JOBS
    assert kinds.get("course") == 3, "课程任务被 standalone 挤掉了"

    # interrupted 也要能被淘汰：52 个 interrupted → 保留 50
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    for i in range(52):
        rec = _make_record(jobs_mod, project, "i-%03d" % i, state="interrupted")
        _put(jobs_mod, rec)
    with jobs_mod._LOCK:
        jobs_mod._prune_locked()
    assert len(jobs_mod._JOBS) == jobs_mod.MAX_JOBS
    assert "i-000" not in jobs_mod._JOBS, "最旧的 interrupted 没被淘汰"


# ---------------------------------------------------------------------------
# P2-4：delete_job 失败保留记录、重试可成功
# ---------------------------------------------------------------------------

def test_delete_failure_keeps_record_then_retry_succeeds(jobs_mod, clean,
                                                         project, monkeypatch):
    """删产物失败（模拟 WinError 32）时记录原样保留且仍可落盘/重启恢复；重试后成功。"""
    job_id = "job-del-fail"
    log_path = project / "logs" / ("webui-%s.log" % job_id)
    log_path.write_text("log", encoding="utf-8")
    work = project / ".cache" / "audio" / "webui" / job_id
    work.mkdir(parents=True)
    (work / "norm.m4a").write_bytes(b"x")
    _put(jobs_mod, _make_record(jobs_mod, project, job_id))
    jobs_mod._persist()

    fail = {"on": True}
    real_rmtree = shutil.rmtree

    def flaky_rmtree(path, *a, **k):
        if fail["on"] and os.path.abspath(str(path)) == os.path.abspath(str(work)):
            raise OSError(32, "模拟文件被占用", str(path))
        return real_rmtree(path, *a, **k)

    monkeypatch.setattr(shutil, "rmtree", flaky_rmtree)

    with pytest.raises(OSError):
        jobs_mod.delete_job(job_id)
    assert _state_of(jobs_mod, job_id) is not None, "删除失败时记录不能丢"

    # 模拟另一线程在失败后落盘 + 重启：记录仍然在
    jobs_mod._persist()
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_LOADED = False
    jobs_mod.init(str(project))
    assert jobs_mod.status(job_id)["state"] == "done"

    fail["on"] = False
    assert jobs_mod.delete_job(job_id) is True
    assert _state_of(jobs_mod, job_id) is None
    assert not log_path.exists()
    assert not work.exists()


# ---------------------------------------------------------------------------
# P2-9：interrupted 的 _ended / standalone 的 _updated
# ---------------------------------------------------------------------------

def test_interrupted_elapsed_frozen_after_restart(jobs_mod, clean, project):
    """重启把 running 标成 interrupted 后，elapsedSec 不应继续随时间增长。"""
    state_dir = project / ".cache" / "webui"
    state_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        "id": "job-was-running", "state": "running", "step": "transcribe",
        "stepIndex": 2, "message": "正在转写…", "audio": "a.m4a",
        "courseId": "demo", "courseName": "演示课",
        "logFile": "logs/webui-job-was-running.log", "outputs": {},
        "error": "", "startedAt": "", "endedAt": "",
        "_created": time.time() - 100,
    }
    (state_dir / "jobs-state.json").write_text(
        json.dumps({"version": 1, "jobs": [rec]}, ensure_ascii=False),
        encoding="utf-8")
    jobs_mod._STATE_LOADED = False
    jobs_mod.init(str(project))

    s1 = jobs_mod.status("job-was-running")
    assert s1["state"] == "interrupted"
    assert s1["endedAt"], "interrupted 应有 endedAt"
    time.sleep(0.08)
    s2 = jobs_mod.status("job-was-running")
    assert s1["elapsedSec"] == s2["elapsedSec"], "interrupted 后 elapsedSec 还在涨"


def test_submit_standalone_sets_updated(jobs_mod, clean, project, monkeypatch):
    """单录音任务初始化时也要写 _updated（否则 updatedAt 为空/回落到 created）。"""
    def fake_run(record):
        jobs_mod._finish(record["id"], jobs_mod.STATE_DONE, "完成")
    monkeypatch.setattr(jobs_mod, "_run_job", fake_run)
    src = project / ".cache" / "uploads" / "s.m4a"
    src.write_bytes(b"\x00" * 128)
    job_id = jobs_mod.submit_standalone(str(project), str(src))
    deadline = time.time() + 10
    while time.time() < deadline:
        snap = jobs_mod.status(job_id)
        if snap["state"] in ("done", "failed", "cancelled"):
            break
        time.sleep(0.02)
    assert snap["state"] == "done"
    assert snap["updatedAt"], "standalone 任务的 updatedAt 不应为空"
    assert _state_of(jobs_mod, job_id).get("_updated"), "_updated 未初始化"


# ---------------------------------------------------------------------------
# P1-11：连接测试的非规范 IP 字面量
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("base_url", [
    "https://127.1",
    "https://0x7f000001",
    "https://2130706433",
    "https://0177.0.0.1",
    "https://intranet",
])
def test_connection_rejects_non_canonical_ip_literals(server, monkeypatch,
                                                       base_url):
    """127.1 / 0x7f000001 / 单段主机名 这些写法必须被拒，且不发请求。"""
    calls = []

    class _Opener:
        def open(self, *a, **k):
            calls.append("open")
            raise AssertionError("校验失败时不应发出请求")

    monkeypatch.setattr(server, "_deepseek_settings",
                        lambda root: ("deepseek-flash", base_url, {}, "C:/x/.env"))
    monkeypatch.setattr(server, "_get_api_key",
                        lambda root, dotenv=None, dotenv_path=None: ("sk-test", "test"))
    monkeypatch.setattr(server.urllib.request, "build_opener",
                        lambda *a, **k: calls.append("build") or _Opener())
    with pytest.raises(ValueError, match="不接受"):
        server.test_deepseek_connection("C:/fake-project")
    assert calls == [], "被拒绝的地址不应进入 opener"


def test_delete_api_maps_oserror_to_409(server, live, monkeypatch):
    """删除产物被 Windows 占用（OSError）时返回 409 + 可读原因，不是 500。"""
    class _J:
        @staticmethod
        def delete_job(jid):
            raise OSError(32, "另一个程序正在使用此文件")

    monkeypatch.setattr(server, "_jobs", lambda: _J)
    headers = json_post_headers(live["port"], token=live["token"])
    st, body = raw_request(live["port"], "POST", "/api/jobs/job-locked/delete",
                           headers, body=json_body())
    assert st == 409, "占用应映射为 409，实际 %s" % st
    assert "被占用" in body.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# P3-10：前端健壮性（源码级断言；JS 语法由 node 检查兜底）
# ---------------------------------------------------------------------------

def test_frontend_course_jobs_robustness_markers():
    html = (WEBUI / "index.html").read_text(encoding="utf-8")
    assert "if(!r.ok) throw new Error('HTTP ' + r.status);" in html, \
        "refreshCourseJobs 未检查 r.ok"
    assert "courseActiveIds" in html and "finished.push(j)" in html \
        and "await refreshCourses(noteFile)" in html, \
        "课程任务结束后没有刷新左侧课程列表"
    assert "coursePollTimer = setTimeout(refreshCourseJobs, 5000);" in html, \
        "轮询出错后没有续约"
    assert html.count("esc(k)") >= 2, "未知 output key 的回退展示未转义"
    # 单录音与课程任务两处都应支持"取消中…"禁用态
    assert html.count("取消中…") >= 2
