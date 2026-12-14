# -*- coding: utf-8 -*-
"""模块 6：课程任务结果管理。

覆盖「功能实施记录.md → 模块 6」的要求：
  · 课程任务也有 30 天保留期，状态里暴露 created/updated/expiresAt/剩余天数依据；
  · 过期清理在启动或访问任务列表时执行，只删**任务专属**产物：
      记录 + 专属日志 logs/webui-<id>.log + 临时工作目录 .cache/audio/webui/<id>/
    绝不删正式产物：data/ 下的笔记、transcripts/ 下的转写稿、audio/ 下的原音频；
  · 删除单个课程任务同上；只有终态可删，运行中拒绝；
  · 路径一律从 root + job_id 重算，不信任状态文件里的绝对路径；
    不安全 job_id / 篡改路径不能导致项目外或 data/ 被删；
  · 清理可重入、Windows 文件锁保留记录、旧记录无 expiresAt 时按 created 兜底；
  · 前端列表接口 GET /api/jobs?kind=course 与删除接口。
"""
import datetime
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from http_helpers import host_header, json_post_headers, json_body, raw_request

TERMINAL = ("done", "failed", "cancelled", "interrupted")

# 真实核心项目的 summarize.py：submit() 要用它的 parse_courses_yaml 解析 courses.yaml
CLASSNOTE = Path(__file__).resolve().parent.parent.parent / "classnote"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def jobs_mod():
    import jobs
    return jobs


def _seed_course_project(root):
    """最小项目根：courses.yaml + src/summarize.py + 课程数据。"""
    root = os.path.abspath(str(root))
    os.makedirs(os.path.join(root, "data"), exist_ok=True)
    os.makedirs(os.path.join(root, "src"), exist_ok=True)
    summarize = os.path.join(root, "src", "summarize.py")
    if not os.path.isfile(summarize):
        # 必须用真实 summarize.py：submit() 调它的 parse_courses_yaml 解析 courses.yaml
        real = CLASSNOTE / "src" / "summarize.py"
        if real.is_file():
            shutil.copy2(str(real), summarize)
        else:
            with open(summarize, "w", encoding="utf-8") as fh:
                fh.write("# stub\n")
    courses = os.path.join(root, "courses.yaml")
    if not os.path.isfile(courses):
        with open(courses, "w", encoding="utf-8") as fh:
            fh.write("defaults:\n  language: zh\ncourses:\n  - id: demo\n"
                     "    data_dir: 演示课\n    name: 演示课\n    category: school\n"
                     "    language: zh\n")
    for sub in ("data/演示课/notes", "audio/演示课", "transcripts/演示课",
                "logs", ".cache/audio/webui", ".cache/uploads", "prompts/courses"):
        os.makedirs(os.path.join(root, *sub.split("/")), exist_ok=True)
    with open(os.path.join(root, "data", "演示课", "notes", "第一讲_笔记.md"),
              "w", encoding="utf-8") as fh:
        fh.write("# 第一讲\n\n用户手改过的课程笔记，任何清理都不该碰。\n")
    with open(os.path.join(root, "audio", "演示课", "第一讲.m4a"), "wb") as fh:
        fh.write(b"\x00" * 128)
    with open(os.path.join(root, "transcripts", "演示课", "第一讲.txt"),
              "w", encoding="utf-8") as fh:
        fh.write("课程转写稿。\n")
    return root


@pytest.fixture
def project(tmp_path):
    return _seed_course_project(tmp_path / "classnote")


@pytest.fixture
def clean(jobs_mod, project, monkeypatch):
    """把 jobs 全局状态指向本测试的假项目根；mock 掉模型/磁盘预检。"""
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
        _wait_all_idle(jobs_mod)
        _drain_queue(jobs_mod)
        with jobs_mod._LOCK:
            jobs_mod._JOBS.clear()
        jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED = saved


@pytest.fixture
def stub_run(jobs_mod, monkeypatch):
    """替换 _run_job：立刻置 done，不跑真实流水线。"""
    def fake_run_job(record):
        jobs_mod._finish(record["id"], jobs_mod.STATE_DONE, "完成")
    monkeypatch.setattr(jobs_mod, "_run_job", fake_run_job)
    return fake_run_job


def _drain_queue(jobs_mod):
    while True:
        try:
            jobs_mod._QUEUE.get_nowait()
            jobs_mod._QUEUE.task_done()
        except Exception:
            return


def _wait_until(predicate, timeout=10, what="条件"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("%s 没有在 %.0f 秒内满足" % (what, timeout))


def _wait_terminal(jobs_mod, job_id, timeout=15):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = jobs_mod.status(job_id)
        if last["state"] in TERMINAL:
            return last
        time.sleep(0.02)
    raise AssertionError("任务 %s 未在 %.0f 秒内结束（最后状态 %r）"
                         % (job_id, timeout, last))


def _wait_all_idle(jobs_mod):
    """等真正提交的任务收尾（伪造记录没有 worker 会推进，别等它们）。"""
    try:
        _wait_until(
            lambda: all(r["state"] in TERMINAL or r.get("_crafted")
                        for r in list(jobs_mod._JOBS.values()))
            and jobs_mod.queue_depth() == 0,
            timeout=5, what="队列空闲")
    except AssertionError:
        pass


def _course_audio(project):
    return os.path.join(project, "audio", "演示课", "第一讲.m4a")


def _log_path(project, job_id):
    return os.path.join(project, "logs", "webui-%s.log" % job_id)


def _work_dir(project, job_id):
    return os.path.join(project, ".cache", "audio", "webui", job_id)


def _submit_course(jobs_mod, project):
    job_id = jobs_mod.submit(str(project), _course_audio(project), "demo")
    assert _wait_terminal(jobs_mod, job_id)["state"] == "done"
    return job_id


def _make_record(jobs_mod, root, job_id, *, state="done", expires_in_days=30,
                 kind="course"):
    now = datetime.datetime.now()
    expires = "" if expires_in_days is None else (
        now + datetime.timedelta(days=expires_in_days)).isoformat(timespec="seconds")
    return {
        "id": job_id, "state": state, "step": "", "stepIndex": 0,
        "message": "", "audio": "第一讲.m4a", "courseId": "demo",
        "courseName": "演示课", "logFile": "logs/webui-%s.log" % job_id,
        "outputs": {}, "error": "", "startedAt": "", "endedAt": "",
        "_root": str(root), "_logAbs": _log_path(root, job_id),
        "_created": time.time(), "_started": None, "_ended": None,
        "_cancel": threading.Event(), "_proc": None,
        "_language": "zh", "_model": "large-v3", "_partial": False,
        "_kind": kind, "_aiSummary": False, "_expiresAt": expires,
        "_taskDir": "", "_audioRel": "", "_updated": time.time(),
        "_audioPath": os.path.join(str(root), "audio", "演示课", "第一讲.m4a"),
        # 测试自造的记录没有 worker 推进；teardown 等待时忽略它
        "_crafted": True,
    }


def _put(jobs_mod, record):
    with jobs_mod._LOCK:
        jobs_mod._JOBS[record["id"]] = record


def _state_of(jobs_mod, job_id):
    with jobs_mod._LOCK:
        return jobs_mod._JOBS.get(job_id)


# ---------------------------------------------------------------------------
# 1. 保留期与时间字段
# ---------------------------------------------------------------------------

def test_course_job_has_30_day_retention(jobs_mod, clean, stub_run, project):
    """提交的课程任务带 30 天保留期（expiresAt 约为 30 天后）。"""
    job_id = _submit_course(jobs_mod, project)
    snap = jobs_mod.status(job_id)
    assert snap["expiresAt"], "课程任务应有 30 天保留期"
    expires = datetime.datetime.fromisoformat(snap["expiresAt"])
    delta = expires - datetime.datetime.now()
    assert datetime.timedelta(days=29) < delta <= datetime.timedelta(days=30, minutes=1)


def test_snapshot_exposes_created_and_updated(jobs_mod, clean, stub_run, project):
    """status() 的 createdAt / updatedAt 是本地时间字符串，且 updatedAt 不早于 createdAt。"""
    job_id = _submit_course(jobs_mod, project)
    snap = jobs_mod.status(job_id)
    for key in ("createdAt", "updatedAt"):
        assert len(snap[key]) == 19 and snap[key][4] == "-" and snap[key][13] == ":", \
            "%s 格式不对：%r" % (key, snap[key])
    assert snap["updatedAt"] >= snap["createdAt"]


def test_list_jobs_kind_filter(jobs_mod, clean, stub_run, project):
    """kind 过滤：course / standalone 各自只返回自己那一类。"""
    course_id = _submit_course(jobs_mod, project)
    standalone_audio = os.path.join(project, ".cache", "uploads", "独立.m4a")
    with open(standalone_audio, "wb") as fh:
        fh.write(b"\x00" * 128)
    standalone_id = jobs_mod.submit_standalone(str(project), standalone_audio)
    assert _wait_terminal(jobs_mod, standalone_id)["state"] == "done"

    course_jobs = jobs_mod.list_jobs(10, kind="course")
    standalone_jobs = jobs_mod.list_jobs(10, kind="standalone")
    assert [j["id"] for j in course_jobs] == [course_id]
    assert [j["id"] for j in standalone_jobs] == [standalone_id]
    # 不带 kind 时两类都在
    assert {j["id"] for j in jobs_mod.list_jobs(10)} == {course_id, standalone_id}


# ---------------------------------------------------------------------------
# 2. 过期清理：只删任务专属产物
# ---------------------------------------------------------------------------

def test_cleanup_expired_course_job_removes_only_task_artifacts(
        jobs_mod, clean, stub_run, project):
    """过期清理：删记录 + 专属日志 + 临时工作目录；笔记/音频/转写原样保留。"""
    job_id = _submit_course(jobs_mod, project)
    work = _work_dir(project, job_id)
    os.makedirs(work, exist_ok=True)
    with open(os.path.join(work, "normalized.m4a"), "wb") as fh:
        fh.write(b"derived")
    assert os.path.isfile(_log_path(project, job_id))

    # 标记为已过期
    with jobs_mod._LOCK:
        jobs_mod._JOBS[job_id]["_expiresAt"] = (
            datetime.datetime.now() - datetime.timedelta(days=1)).isoformat()

    jobs_mod.cleanup_expired(str(project))

    assert _state_of(jobs_mod, job_id) is None, "过期任务记录应被清掉"
    assert not os.path.exists(_log_path(project, job_id)), "专属日志应删除"
    assert not os.path.exists(work), "临时工作目录应删除"
    # 正式产物必须都在
    assert os.path.isfile(os.path.join(project, "data", "演示课", "notes", "第一讲_笔记.md"))
    assert os.path.isfile(os.path.join(project, "audio", "演示课", "第一讲.m4a"))
    assert os.path.isfile(os.path.join(project, "transcripts", "演示课", "第一讲.txt"))


def test_cleanup_expired_keeps_unexpired_course_job(jobs_mod, clean, stub_run,
                                                     project):
    job_id = _submit_course(jobs_mod, project)
    jobs_mod.cleanup_expired(str(project))
    assert _state_of(jobs_mod, job_id) is not None, "未过期任务不能被清"
    assert os.path.isfile(_log_path(project, job_id))


def test_cleanup_expired_course_tolerates_missing_artifacts(jobs_mod, clean,
                                                            project):
    """日志/工作目录本来就不在了：记录仍要清掉，不能永远滞留。"""
    job_id = "job-missing-artifacts"
    _put(jobs_mod, _make_record(jobs_mod, project, job_id, expires_in_days=-1))
    assert not os.path.exists(_log_path(project, job_id))

    jobs_mod.cleanup_expired(str(project))
    assert _state_of(jobs_mod, job_id) is None


def test_cleanup_expired_skips_active_course_job(jobs_mod, clean, project):
    """排队/运行中的任务即使 expiresAt 已过也不清（不能删正在跑的东西）。"""
    for state in ("queued", "running"):
        job_id = "job-" + state
        rec = _make_record(jobs_mod, project, job_id, state=state,
                           expires_in_days=-1)
        rec["_expiresAt"] = (datetime.datetime.now()
                             - datetime.timedelta(days=1)).isoformat()
        _put(jobs_mod, rec)
    jobs_mod.cleanup_expired(str(project))
    assert _state_of(jobs_mod, "job-queued") is not None
    assert _state_of(jobs_mod, "job-running") is not None


def test_cleanup_expired_old_record_falls_back_to_created(jobs_mod, clean,
                                                          project):
    """旧记录没有 _expiresAt：按创建时间兜底（创建 31 天前 → 过期）。"""
    old = _make_record(jobs_mod, project, "job-old", expires_in_days=None)
    old["_created"] = time.time() - 31 * 86400
    _put(jobs_mod, old)
    fresh = _make_record(jobs_mod, project, "job-new", expires_in_days=None)
    fresh["_created"] = time.time() - 5 * 86400
    _put(jobs_mod, fresh)

    jobs_mod.cleanup_expired(str(project))
    assert _state_of(jobs_mod, "job-old") is None
    assert _state_of(jobs_mod, "job-new") is not None


def test_cleanup_expired_is_idempotent(jobs_mod, clean, stub_run, project):
    """清理可重入：连跑两次不报错、不误删。"""
    job_id = _submit_course(jobs_mod, project)
    with jobs_mod._LOCK:
        jobs_mod._JOBS[job_id]["_expiresAt"] = (
            datetime.datetime.now() - datetime.timedelta(days=1)).isoformat()
    jobs_mod.cleanup_expired(str(project))
    jobs_mod.cleanup_expired(str(project))
    jobs_mod.cleanup_expired(str(project))
    assert os.path.isfile(os.path.join(project, "data", "演示课", "notes", "第一讲_笔记.md"))


# ---------------------------------------------------------------------------
# 3. 路径归属：不信任状态文件里的路径
# ---------------------------------------------------------------------------

def test_cleanup_ignores_tampered_paths_in_course_record(jobs_mod, clean,
                                                         project):
    """状态文件里的 _logAbs/_workDir/_taskDir 被改成 data/：一个都不能删。"""
    job_id = "job-tampered"
    rec = _make_record(jobs_mod, project, job_id, expires_in_days=-1)
    note = os.path.join(project, "data", "演示课", "notes", "第一讲_笔记.md")
    rec["_logAbs"] = note
    rec["_workDir"] = os.path.join(project, "data")
    rec["_taskDir"] = os.path.join(project, "data")
    rec["logFile"] = "data/演示课/notes/第一讲_笔记.md"
    _put(jobs_mod, rec)

    jobs_mod.cleanup_expired(str(project))

    assert os.path.isfile(note), "笔记被清理器误删（路径被篡改）"
    assert os.path.isdir(os.path.join(project, "data", "演示课", "notes"))
    assert _state_of(jobs_mod, job_id) is None, "记录本身仍应被清掉"


def test_cleanup_unsafe_job_id_deletes_nothing(jobs_mod, clean, tmp_path):
    """id 含 `../`：按 id 拼路径会逃出项目 —— 清理时不许删任何文件。"""
    root = tmp_path / "proj2"
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)
    victim = outside / "keep.txt"
    victim.write_text("不能删", encoding="utf-8")
    os.makedirs(os.path.join(str(root), "data"), exist_ok=True)
    os.makedirs(os.path.join(str(root), "logs"), exist_ok=True)

    job_id = "../outside"
    rec = _make_record(jobs_mod, str(root), "x", expires_in_days=-1)
    rec["id"] = job_id
    rec["_root"] = str(root)
    with jobs_mod._LOCK:
        jobs_mod._JOBS[job_id] = rec

    jobs_mod.cleanup_expired(str(root))

    assert victim.read_text(encoding="utf-8") == "不能删"
    assert _state_of(jobs_mod, job_id) is None, "坏记录清掉即可（文件不动）"


# ---------------------------------------------------------------------------
# 4. 删除单个课程任务
# ---------------------------------------------------------------------------

def test_delete_course_job_refuses_running(jobs_mod, clean, project):
    job_id = "job-running-c"
    _put(jobs_mod, _make_record(jobs_mod, project, job_id, state="running"))
    assert jobs_mod.delete_job(job_id) is False
    assert _state_of(jobs_mod, job_id) is not None


def test_delete_course_job_refuses_unsafe_job_id(jobs_mod, clean, project):
    """不安全的 id：拒绝删除（连记录都不动）。"""
    job_id = "../evil"
    rec = _make_record(jobs_mod, project, "x")
    rec["id"] = job_id
    _put(jobs_mod, rec)
    assert jobs_mod.delete_job(job_id) is False
    assert _state_of(jobs_mod, job_id) is not None


def test_delete_course_job_tolerates_missing_log_and_workdir(jobs_mod, clean,
                                                             project):
    """日志/工作目录已不在：删除记录仍应成功（不能因 FileNotFound 失败）。"""
    job_id = "job-gone-artifacts"
    _put(jobs_mod, _make_record(jobs_mod, project, job_id))
    assert jobs_mod.delete_job(job_id) is True
    assert _state_of(jobs_mod, job_id) is None


def test_delete_course_job_does_not_follow_tampered_paths(jobs_mod, clean,
                                                          project):
    """删除只删规范路径（root+id 算出来的），不碰记录里被篡改的路径。"""
    job_id = "job-tampered-delete"
    rec = _make_record(jobs_mod, project, job_id)
    note = os.path.join(project, "data", "演示课", "notes", "第一讲_笔记.md")
    rec["_logAbs"] = note
    rec["_workDir"] = os.path.join(project, "data")
    rec["_taskDir"] = os.path.join(project, "data")
    _put(jobs_mod, rec)

    assert jobs_mod.delete_job(job_id) is True
    assert os.path.isfile(note), "笔记被误删"
    assert os.path.isfile(os.path.join(project, "audio", "演示课", "第一讲.m4a"))


# ---------------------------------------------------------------------------
# 5. 孤儿临时目录扫描
# ---------------------------------------------------------------------------

def test_orphan_workdir_scan_respects_active_jobs(jobs_mod, clean, project):
    """`.cache/audio/webui/<id>` 的孤儿扫描：旧的删，运行中的/新的留。"""
    old = time.time() - 40 * 86400
    stale = os.path.join(project, ".cache", "audio", "webui", "job-stale")
    active = os.path.join(project, ".cache", "audio", "webui", "job-active")
    fresh = os.path.join(project, ".cache", "audio", "webui", "job-fresh")
    for d in (stale, active, fresh):
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "x.m4a"), "wb") as fh:
            fh.write(b"x")
    os.utime(stale, (old, old))
    os.utime(active, (old, old))
    # active 任务仍在运行 → 哪怕目录很旧也不能删
    _put(jobs_mod, _make_record(jobs_mod, project, "job-active", state="running"))

    jobs_mod.cleanup_expired(str(project))

    assert not os.path.exists(stale), "过期的孤儿工作目录应被清"
    assert os.path.isdir(active), "运行中任务的工作目录不能被删"
    assert os.path.isdir(fresh), "新目录不能被删"


# ---------------------------------------------------------------------------
# 6. 重启后状态一致
# ---------------------------------------------------------------------------

def test_retention_and_times_survive_restart(jobs_mod, clean, stub_run, project):
    """重启恢复后：状态、expiresAt、createdAt/updatedAt 仍在；不自动重跑。"""
    job_id = _submit_course(jobs_mod, project)
    before = jobs_mod.status(job_id)

    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_LOADED = False
    jobs_mod.init(str(project))

    after = jobs_mod.status(job_id)
    assert after["state"] == "done"
    assert after["expiresAt"] == before["expiresAt"]
    assert after["createdAt"] == before["createdAt"]
    assert after["updatedAt"] == before["updatedAt"]
    assert jobs_mod.queue_depth() == 0, "重启不应把历史任务重新入队"


def test_interrupted_course_job_is_retryable(jobs_mod, clean, stub_run, project):
    """重启后 running → interrupted；这类课程任务可以重试。"""
    rec = _make_record(jobs_mod, project, "job-was-running", state="running")
    _put(jobs_mod, rec)
    jobs_mod._persist()
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_LOADED = False
    jobs_mod.init(str(project))
    snap = jobs_mod.status("job-was-running")
    assert snap["state"] == "interrupted"
    # 重试走 submit()：需要课程配置在项目根里（project 已 seed）
    new_id = jobs_mod.retry_job("job-was-running")
    assert new_id and new_id != "job-was-running"
    assert _wait_terminal(jobs_mod, new_id)["state"] == "done"


# ---------------------------------------------------------------------------
# 7. HTTP 接口：列表过滤、访问触发清理、删除
# ---------------------------------------------------------------------------

@pytest.fixture
def live_jobs(live, jobs_mod, monkeypatch):
    monkeypatch.setattr(jobs_mod, "_model_complete", lambda *a, **k: True)
    monkeypatch.setattr(jobs_mod, "_check_disk_space", lambda *a, **k: None)
    saved = (jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED)
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_ROOT = str(live["root"])
    jobs_mod._STATE_LOADED = False
    try:
        yield live
    finally:
        _wait_all_idle(jobs_mod)
        _drain_queue(jobs_mod)
        with jobs_mod._LOCK:
            jobs_mod._JOBS.clear()
        jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED = saved


def test_api_jobs_kind_filter_and_cleanup_trigger(live_jobs, jobs_mod):
    """GET /api/jobs?kind=course 只回课程任务；且访问列表会触发过期清理。"""
    root = str(live_jobs["root"])
    port = live_jobs["port"]
    stale = _make_record(jobs_mod, root, "job-expired-api", expires_in_days=-1)
    _put(jobs_mod, stale)
    fresh = _make_record(jobs_mod, root, "job-fresh-api")
    _put(jobs_mod, fresh)
    standalone = _make_record(jobs_mod, root, "job-sa-api",
                              expires_in_days=30, kind="standalone")
    standalone["_taskDir"] = os.path.join(root, ".cache", "standalone", "job-sa-api")
    _put(jobs_mod, standalone)

    status, body = raw_request(port, "GET", "/api/jobs?kind=course",
                               host_header(port))
    assert status == 200
    data = __import__("json").loads(body)
    ids = [j["id"] for j in data["jobs"]]
    assert "job-fresh-api" in ids
    assert "job-expired-api" not in ids, "访问列表时应顺带清掉过期记录"
    assert "job-sa-api" not in ids, "kind=course 不应返回 standalone"
    assert _state_of(jobs_mod, "job-expired-api") is None


def test_api_delete_course_job(live_jobs, jobs_mod):
    """POST /api/jobs/<id>/delete：课程任务可删，正式产物保留。"""
    root = str(live_jobs["root"])
    port = live_jobs["port"]
    token = live_jobs["token"]
    note = os.path.join(root, "data", "演示课", "notes", "第一讲_笔记.md")
    os.makedirs(os.path.dirname(note), exist_ok=True)
    with open(note, "w", encoding="utf-8") as fh:
        fh.write("# 笔记\n")
    rec = _make_record(jobs_mod, root, "job-del-api")
    _put(jobs_mod, rec)

    headers = json_post_headers(port, token=token)
    status, body = raw_request(port, "POST", "/api/jobs/job-del-api/delete",
                               headers, body=json_body())
    assert status == 200, body[:200]
    assert _state_of(jobs_mod, "job-del-api") is None
    assert os.path.isfile(note), "删除课程任务不能删笔记"


def test_api_delete_running_course_job_409(live_jobs, jobs_mod):
    root = str(live_jobs["root"])
    port = live_jobs["port"]
    token = live_jobs["token"]
    _put(jobs_mod, _make_record(jobs_mod, root, "job-run-api", state="running"))
    headers = json_post_headers(port, token=token)
    status, body = raw_request(port, "POST", "/api/jobs/job-run-api/delete",
                               headers, body=json_body())
    assert status == 409
    assert _state_of(jobs_mod, "job-run-api") is not None


def test_api_jobs_requires_valid_token_for_delete(live_jobs, jobs_mod):
    """删除是写接口：无 token 必须 403。"""
    root = str(live_jobs["root"])
    port = live_jobs["port"]
    _put(jobs_mod, _make_record(jobs_mod, root, "job-auth-api"))
    headers = json_post_headers(port)               # 不带 token
    status, _body = raw_request(port, "POST", "/api/jobs/job-auth-api/delete",
                                headers, body=json_body())
    assert status == 403
    assert _state_of(jobs_mod, "job-auth-api") is not None
