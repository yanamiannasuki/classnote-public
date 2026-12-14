# -*- coding: utf-8 -*-
"""独立录音（standalone）任务全流程测试。

覆盖范围（对应「独立录音工作流」实施记录）
------------------------------------------
1. **提交**：不需要课程 id，任务 ``kind == "standalone"``，输入/产物归档在
   ``.cache/standalone/<任务 ID>/``；
2. **列表隔离**：``list_jobs()`` 同时返回课程任务与独立任务且 ``kind`` 可区分，
   ``GET /api/standalone`` 只返回独立任务；
3. **取消**：运行中取消只表示"请求已受理"（state 仍是 running、
   ``cancelRequested`` 为 True），排队中取消的任务不会被执行；
4. **重试**：失败/中断任务可重试，新任务保留语言、模型、AI 总结设置；
   重复重试每次都产生新任务（不去重），已完成/运行中/不存在/已取消的任务不能重试；
5. **删除**：独立任务可提前删除，只删 ``.cache/standalone/<ID>/``；
   课程笔记、课程原音频、课程转写文件以及任务不拥有的源音频都不受影响；
6. **30 天保留期**：``status()`` 暴露 ``expiresAt``；过期任务在
   ``cleanup_expired()`` 后连记录带目录一起清掉；重启只把 running/queued
   标成 ``interrupted``，**绝不自动重跑**；
7. **上传暂存清理**：``.cache/uploads/`` 里超过 30 天的孤立文件被删除，
   未过期的保留；没有任务记录的过期任务目录也会被清掉；
8. **未配置 API Key**：AI 总结失败时任务标记 failed，但转写产物仍在
   ``outputs`` 里且可导出；未开启 AI 总结时完全不调用总结。

安全约束
--------
* 所有执行入口都 mock：常规用例 mock ``jobs._run_job``；"真实分支"用例只
  mock ``_probe_audio`` / ``_prepare_audio`` / ``_run_command``（子进程启动点），
  绝不真的启动转写、GPU 或付费 API；
* ``_model_complete`` / ``_check_disk_space`` 按真实意图 mock（临时项目根里
  不可能有数 GB 模型，理由与 ``test_job_queue.py`` 相同），队列状态机、
  持久化、清理、删除逻辑本身没有任何放宽；
* 项目根一律用 ``tmp_path`` 构造，不碰真实 ``data/``、不读真实 ``.env``、
  不访问外网（HTTP 只连 127.0.0.1 的临时端口）。

``live`` 夹具来自 conftest：在临时端口起真实 HTTP 服务；本文件把它接到
jobs 模块的全局状态，并放掉环境相关性预检。
"""
import datetime
import io
import json
import math
import os
import queue
import shutil
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from http_helpers import host_header, json_body, json_post_headers, raw_request

CLASSNOTE = Path(__file__).resolve().parent.parent.parent / "classnote"

# 一个"文件头像 m4a"的最小字节串；本文件绝不真正解码音频
FAKE_M4A = b"\x00\x00\x00\x20" + b"ftypM4A " + b"\x00" * 256

DAY = 86400
TERMINAL = ("done", "failed", "cancelled", "interrupted")


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def jobs_mod():
    import jobs
    return jobs


def _seed_course_project(root):
    """补齐课程任务所需的最小结构：courses.yaml + src/summarize.py。"""
    root = Path(root)
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "src").mkdir(parents=True, exist_ok=True)
    summarize = root / "src" / "summarize.py"
    real = CLASSNOTE / "src" / "summarize.py"
    if not summarize.is_file() and real.is_file():
        shutil.copy2(real, summarize)
    courses = root / "courses.yaml"
    if not courses.is_file():
        courses.write_text(
            "defaults:\n  language: zh\ncourses:\n  - id: demo\n"
            "    data_dir: 演示课\n    name: 演示课\n    category: school\n"
            "    language: zh\n",
            encoding="utf-8")


@pytest.fixture
def project(tmp_path):
    """假项目根：既有课程数据（笔记/原音频/转写），也有独立任务需要的目录。

    ★ 这些课程文件是"删除独立任务不能误删别人东西"的对照组，全程不修改它们。
    """
    root = tmp_path / "classnote"
    _seed_course_project(root)
    (root / "data" / "演示课" / "notes").mkdir(parents=True, exist_ok=True)
    (root / "audio" / "演示课").mkdir(parents=True, exist_ok=True)
    (root / "transcripts" / "演示课").mkdir(parents=True, exist_ok=True)
    (root / ".cache" / "uploads").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)

    (root / "data" / "演示课" / "notes" / "第一讲_笔记.md").write_text(
        "# 第一讲\n\n这是用户手改过的课程笔记，任何任务删除都不该碰它。\n",
        encoding="utf-8")
    (root / "audio" / "演示课" / "第一讲.m4a").write_bytes(FAKE_M4A)
    (root / "transcripts" / "演示课" / "第一讲.txt").write_text(
        "课程转写稿：第一段。\n", encoding="utf-8")
    return root


@pytest.fixture
def clean(jobs_mod, project, monkeypatch):
    """把 jobs 模块的全局状态指向本测试的假项目根，测完还原。

    模型完整性/磁盘空间预检 mock 掉（理由见模块 docstring）；队列状态机、
    持久化、清理逻辑一律走真实实现。

    ★ worker 线程是全局的、只启动一次，绝不能在这里重置 ``_WORKER_STARTED``，
      否则会再起一个 worker，把"串行"断言全部破坏。
    """
    monkeypatch.setattr(jobs_mod, "_model_complete", lambda *a, **k: True)
    monkeypatch.setattr(jobs_mod, "_check_disk_space", lambda *a, **k: None)
    saved = (jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED)
    _reset_job_state(jobs_mod, str(project))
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
    """可控替身执行入口（替换 ``jobs._run_job``），不启动任何真实流水线。

    ``gate``：设置后任务停在 running，测试用 ``Event.set()`` 精确放行，
              不靠 sleep 赌时序；
    ``run`` ：自定义收尾动作（写产物/抛异常/直接置终态），默认置 done。
    """
    state = {"started": [], "gate": None, "run": None}

    def fake_run_job(record):
        state["started"].append(record["id"])
        gate = state["gate"]
        if gate is not None:
            gate.wait(timeout=30)
        run = state["run"]
        if run is not None:
            run(record)
        else:
            jobs_mod._finish(record["id"], jobs_mod.STATE_DONE, "完成")

    monkeypatch.setattr(jobs_mod, "_run_job", fake_run_job)
    return state


@pytest.fixture
def live_jobs(live, jobs_mod, stub_run, monkeypatch):
    """conftest 的 ``live``（真实临时 HTTP 服务）+ jobs 全局状态指向同一个根。"""
    monkeypatch.setattr(jobs_mod, "_model_complete", lambda *a, **k: True)
    monkeypatch.setattr(jobs_mod, "_check_disk_space", lambda *a, **k: None)
    saved = (jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED)
    _reset_job_state(jobs_mod, str(live["root"]))
    try:
        yield live
    finally:
        _wait_all_idle(jobs_mod)
        _drain_queue(jobs_mod)
        with jobs_mod._LOCK:
            jobs_mod._JOBS.clear()
        jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED = saved


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _reset_job_state(jobs_mod, root):
    """清空队列与内存任务表，把状态文件根指向 root。"""
    _drain_queue(jobs_mod)
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_ROOT = str(root)
    jobs_mod._STATE_LOADED = False


def _drain_queue(jobs_mod):
    while True:
        try:
            jobs_mod._QUEUE.get_nowait()
            jobs_mod._QUEUE.task_done()
        except queue.Empty:
            return


def _wait_all_idle(jobs_mod, timeout=15):
    """等所有任务收尾、队列排空（夹具收尾用，避免污染下一个测试）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with jobs_mod._LOCK:
            pending = [r for r in jobs_mod._JOBS.values()
                       if r["state"] not in jobs_mod.TERMINAL_STATES
                       and r["state"] != jobs_mod.STATE_INTERRUPTED]
        if not pending and jobs_mod.queue_depth() == 0:
            return
        time.sleep(0.02)


def _make_audio(root, name, source_dir=".cache/uploads"):
    folder = Path(root) / source_dir
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(FAKE_M4A)
    return path


def _submit_standalone(jobs_mod, root, name="lecture.m4a",
                       source_dir=".cache/uploads", **kwargs):
    """在假项目根里造一个音频并提交独立任务，返回 (job_id, 源文件路径)。"""
    source = _make_audio(root, name, source_dir)
    job_id = jobs_mod.submit_standalone(str(root), str(source), **kwargs)
    return job_id, source


def _task_dir(root, job_id):
    return Path(root) / ".cache" / "standalone" / job_id


def _wait_until(predicate, timeout=10, what="条件"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("%s 没有在 %.0f 秒内满足" % (what, timeout))


def _wait_terminal(jobs_mod, job_id, timeout=15):
    """轮询到终态；确定性来自"状态机一定会推进"，不是 sleep 赌时序。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = jobs_mod.status(job_id)
        if last["state"] in TERMINAL:
            return last
        time.sleep(0.02)
    raise AssertionError("任务 %s 没有在 %.0f 秒内结束，最后状态：%r"
                         % (job_id, timeout, last))


def _days_left(expires_at):
    """与 index.html 完全一致的剩余天数算法（向上取整、最小 0）。"""
    expires = datetime.datetime.fromisoformat(expires_at)
    delta = (expires - datetime.datetime.now()).total_seconds()
    return max(0, math.ceil(delta / DAY))


def _write_transcripts(jobs_mod, record):
    """模拟转写步骤：写出 txt/srt/json 三种产物并在任务记录里登记 outputs。

    与 ``jobs._run_job`` 的 standalone 分支保持同一约定（相对项目根的 POSIX
    路径），这样导出/下载接口可以直接用真实实现验证。
    """
    txt = Path(record["_txtPath"])
    srt = Path(record["_srtPath"])
    js = Path(record["_jsonPath"])
    for path in (txt, srt, js):
        path.parent.mkdir(parents=True, exist_ok=True)
    txt.write_text("今天讲的是单元测试。\n第二段内容。\n", encoding="utf-8")
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\n今天讲的是单元测试。\n\n"
        "2\n00:00:02,000 --> 00:00:04,000\n第二段内容。\n\n",
        encoding="utf-8")
    js.write_text(json.dumps(
        {"segments": [{"text": "今天讲的是单元测试。"},
                      {"text": "第二段内容。"}]}, ensure_ascii=False),
        encoding="utf-8")
    outputs = {
        "transcript": jobs_mod._rel_path(record["_root"], str(txt)),
        "srt": jobs_mod._rel_path(record["_root"], str(srt)),
        "json": jobs_mod._rel_path(record["_root"], str(js)),
    }
    with jobs_mod._LOCK:
        current = jobs_mod._JOBS.get(record["id"])
        if current is not None:
            current["outputs"] = dict(outputs)
    return outputs


def _rewrite_persisted_state(jobs_mod, root, job_id, **changes):
    """直接改状态文件里某个任务的字段，用来模拟"重启前正在跑"等历史状态。"""
    path = Path(jobs_mod._state_path(str(root)))
    payload = json.loads(path.read_text(encoding="utf-8"))
    for item in payload["jobs"]:
        if item["id"] == job_id:
            item.update(changes)
            break
    else:
        raise AssertionError("状态文件里没有任务 %s" % job_id)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _set_old_mtime(path, days=31):
    stamp = time.time() - days * DAY
    os.utime(str(path), (stamp, stamp))


def _http_get(live, path):
    return raw_request(live["port"], "GET", path, host_header(live["port"]))


def _get_json(live, path):
    status, body = _http_get(live, path)
    data = json.loads(body.decode("utf-8")) if body else {}
    return status, data


def _http_post(live, path, payload=None):
    return raw_request(live["port"], "POST", path,
                       json_post_headers(live["port"], live["token"]),
                       json_body(**(payload or {})))


def _post_json(live, path, payload=None):
    status, body = _http_post(live, path, payload)
    data = json.loads(body.decode("utf-8")) if body else {}
    return status, data


def _export_zip(live, job_id):
    status, body = _http_get(live, "/api/jobs/%s/export" % job_id)
    assert status == 200, "导出失败（%s）：%s" % (
        status, body[:300].decode("utf-8", "replace"))
    return zipfile.ZipFile(io.BytesIO(body))


def _load_project_summarize(project):
    """按任务根加载 summarize.py，确保 mock 打在 ``_summarize_standalone`` 用的模块上。"""
    src = str(Path(project) / "src")
    sys.modules.pop("summarize", None)
    if src in sys.path:
        sys.path.remove(src)
    sys.path.insert(0, src)
    import summarize
    return summarize


def _patch_no_api_key(monkeypatch, project):
    """模拟"本机没配置 DeepSeek API Key"：连 .env / 环境变量也都不读。"""
    import secrets_store
    monkeypatch.setattr(secrets_store, "load_api_key", lambda: None)
    summarize = _load_project_summarize(project)
    monkeypatch.setattr(summarize, "load_project_dotenv",
                        lambda: ({}, str(Path(project) / ".env")))
    monkeypatch.setattr(summarize, "resolve_api_key", lambda *a, **k: (None, None))
    return summarize


# ===========================================================================
# 1. 提交独立录音任务
# ===========================================================================

def test_submit_standalone_creates_isolated_task_dir(jobs_mod, clean,
                                                     stub_run, project):
    """提交单录音任务：不需要课程 id，kind=standalone，产物在自己的任务目录。

    断言点：
    * 返回值是 job id，``status()["kind"] == "standalone"``、课程字段为空；
    * 目录结构 ``.cache/standalone/<id>/{audio,transcripts,task.log}`` 齐全；
    * 上传暂存文件在复制进任务目录后立刻移除（不保留双份）；
    * ``expiresAt`` 是 30 天后（页面据此显示剩余天数）。
    """
    job_id, source = _submit_standalone(
        jobs_mod, project, name="lecture.m4a",
        language="zh", ai_summary=False, model="small")

    assert isinstance(job_id, str) and job_id.startswith("job-")
    snap = jobs_mod.status(job_id)
    assert snap["kind"] == "standalone"
    assert snap["courseId"] == "", "独立录音不应该绑定课程"
    assert snap["courseName"] == "单录音处理"
    assert snap["language"] == "zh"
    assert snap["model"] == "small"
    assert snap["aiSummary"] is False

    task_dir = _task_dir(project, job_id)
    archived = task_dir / "audio" / "lecture.m4a"
    assert task_dir.is_dir(), "任务目录必须落在 .cache/standalone/<任务ID>/"
    assert archived.is_file()
    assert archived.read_bytes() == FAKE_M4A, "源音频应被原样归档进任务目录"
    assert (task_dir / "transcripts").is_dir()
    assert (task_dir / "task.log").is_file()
    assert snap["logFile"] == ".cache/standalone/%s/task.log" % job_id
    assert snap["downloads"]["audio"] == \
        ".cache/standalone/%s/audio/lecture.m4a" % job_id

    # 上传暂存文件已复制进任务目录，必须立即移除（否则同一段录音占两份磁盘）
    assert not source.exists(), "上传暂存文件应在归档后删除"
    assert _days_left(snap["expiresAt"]) == 30, \
        "独立任务从创建起保留 30 天，实际：%s" % snap["expiresAt"]

    assert _wait_terminal(jobs_mod, job_id)["state"] == "done"


def test_submit_standalone_does_not_require_course_config(
        jobs_mod, clean, stub_run, project):
    """只有 data/ 的空项目根也能提交：独立录音不依赖 courses.yaml / 课程 id。"""
    bare = project / "bare-root"
    (bare / "data").mkdir(parents=True)
    assert not (bare / "courses.yaml").exists()
    assert not (bare / "src").exists()

    job_id, _source = _submit_standalone(jobs_mod, bare, name="随便一段.m4a")
    snap = jobs_mod.status(job_id)
    assert snap["kind"] == "standalone"
    assert snap["courseId"] == ""
    assert (_task_dir(bare, job_id) / "audio" / "随便一段.m4a").is_file()
    assert _wait_terminal(jobs_mod, job_id)["state"] == "done"


def test_real_standalone_pipeline_registers_outputs(jobs_mod, clean, project,
                                                    monkeypatch):
    """执行真实的 ``_run_job`` standalone 分支（只 mock 掉子进程启动点）。

    验证真实代码把自己的产物登记进 ``outputs``：transcript/srt/json，
    未开启 AI 总结时**不调用**总结，任务以 done 收尾。
    """
    def fake_probe(record, python_exe, src_dir):
        return {"volumeDb": None, "duration": "", "sampleRate": ""}

    def fake_prepare(record, python_exe, src_dir):
        return record["_audioPath"]

    def fake_run_command(record, cmd, timeout_sec, label):
        assert label == "转写", "standalone 分支只应调用转写子进程，实际：%s" % label
        _write_transcripts(jobs_mod, record)
        return 0

    summarize_calls = []
    monkeypatch.setattr(jobs_mod, "_probe_audio", fake_probe)
    monkeypatch.setattr(jobs_mod, "_prepare_audio", fake_prepare)
    monkeypatch.setattr(jobs_mod, "_run_command", fake_run_command)
    monkeypatch.setattr(jobs_mod, "_summarize_standalone",
                        lambda *a, **k: summarize_calls.append(a))

    job_id, _source = _submit_standalone(jobs_mod, project, name="真实分支.m4a",
                                         ai_summary=False)
    snap = _wait_terminal(jobs_mod, job_id)

    assert snap["state"] == "done", snap["error"]
    assert summarize_calls == [], "未开启 AI 总结时不应调用总结"
    assert set(snap["outputs"]) == {"transcript", "srt", "json"}
    for rel in snap["outputs"].values():
        assert (project / rel).is_file(), "登记的产物必须真实存在：%s" % rel
    assert snap["stepIndex"] == 5, "standalone 五步都完成时 stepIndex 应为 5"


def test_api_submit_standalone_returns_job(live_jobs, jobs_mod, stub_run):
    """POST /api/standalone 受理提交，返回值可查询且 task 目录已建立。"""
    source = _make_audio(live_jobs["root"], "接口提交.m4a")
    status, data = _post_json(live_jobs, "/api/standalone",
                              {"path": str(source), "language": "en",
                               "aiSummary": False})
    assert status == 202, data
    job_id = data["id"]

    assert _wait_terminal(jobs_mod, job_id)["state"] == "done"
    status, job = _get_json(live_jobs, "/api/jobs/%s" % job_id)
    assert status == 200
    assert job["kind"] == "standalone"
    assert job["language"] == "en"
    assert not source.exists(), "接口提交后上传暂存文件也应被移除"

    task_dir = _task_dir(live_jobs["root"], job_id)
    assert (task_dir / "audio" / "接口提交.m4a").is_file()


# ===========================================================================
# 2. 任务列表隔离
# ===========================================================================

def test_list_jobs_distinguishes_standalone_and_course(jobs_mod, clean,
                                                       stub_run, project):
    """``list_jobs()`` 里两种任务并存，靠 kind / courseId 可区分。"""
    course_audio = project / "audio" / "演示课" / "第一讲.m4a"
    course_id = jobs_mod.submit(str(project), str(course_audio), "demo")
    standalone_id, _source = _submit_standalone(jobs_mod, project,
                                                name="独立录音.m4a")
    assert _wait_terminal(jobs_mod, course_id)["state"] == "done"
    assert _wait_terminal(jobs_mod, standalone_id)["state"] == "done"

    jobs_list = jobs_mod.list_jobs(10)
    by_id = {item["id"]: item for item in jobs_list}
    assert set(by_id) == {course_id, standalone_id}

    assert by_id[course_id]["kind"] == "course"
    assert by_id[course_id]["courseId"] == "demo"
    assert by_id[standalone_id]["kind"] == "standalone"
    assert by_id[standalone_id]["courseId"] == ""
    assert by_id[standalone_id]["expiresAt"], "独立任务要带保留期"
    # 模块 6 起：课程任务同样有 30 天保留期（只清记录/专属日志/临时目录，不删正式产物）
    assert by_id[course_id]["expiresAt"], "课程任务也要带 30 天保留期"


def test_api_standalone_lists_only_standalone_jobs(live_jobs, jobs_mod,
                                                   stub_run):
    """GET /api/standalone 只返回独立任务；GET /api/jobs 里两者都在。"""
    root = live_jobs["root"]
    _seed_course_project(root)
    course_audio = root / "audio" / "演示课" / "第一讲.m4a"
    course_audio.parent.mkdir(parents=True, exist_ok=True)
    course_audio.write_bytes(FAKE_M4A)
    course_id = jobs_mod.submit(str(root), str(course_audio), "demo")
    assert _wait_terminal(jobs_mod, course_id)["state"] == "done"

    standalone_id, _source = _submit_standalone(jobs_mod, root,
                                                name="独立.m4a")
    assert _wait_terminal(jobs_mod, standalone_id)["state"] == "done"

    status, data = _get_json(live_jobs, "/api/standalone")
    assert status == 200
    ids = [item["id"] for item in data["jobs"]]
    assert ids == [standalone_id], "独立任务列表里混入了别的任务：%r" % ids
    assert all(item["kind"] == "standalone" for item in data["jobs"])

    status, data = _get_json(live_jobs, "/api/jobs")
    assert status == 200
    kinds = {item["id"]: item["kind"] for item in data["jobs"]}
    assert kinds[course_id] == "course"
    assert kinds[standalone_id] == "standalone"


# ===========================================================================
# 3. 取消
# ===========================================================================

def test_cancel_queued_standalone_never_runs(jobs_mod, clean, stub_run,
                                             project):
    """排队中的独立任务取消后必须变成 cancelled，且**从未被执行**。"""
    stub_run["gate"] = threading.Event()
    first, _ = _submit_standalone(jobs_mod, project, name="first.m4a")
    _wait_until(lambda: jobs_mod.status(first)["state"] == "running",
                what="第一个任务进入 running")

    second, _ = _submit_standalone(jobs_mod, project, name="second.m4a")
    assert jobs_mod.status(second)["state"] == "queued"
    assert jobs_mod.cancel(second) is True

    stub_run["gate"].set()
    assert _wait_terminal(jobs_mod, first)["state"] == "done"
    assert _wait_terminal(jobs_mod, second)["state"] == "cancelled"
    assert second not in stub_run["started"], "被取消的排队任务仍被执行了"


def test_cancel_running_standalone_keeps_running_until_stopped(
        jobs_mod, clean, stub_run, project):
    """运行中取消：返回 True 只代表"请求受理"，state 仍 running。"""
    stub_run["gate"] = threading.Event()

    def cancel_aware_run(record):
        if record["_cancel"].is_set():
            raise jobs_mod._JobCancelled()
        jobs_mod._finish(record["id"], jobs_mod.STATE_DONE, "完成")

    stub_run["run"] = cancel_aware_run

    job_id, _source = _submit_standalone(jobs_mod, project, name="取消我.m4a")
    _wait_until(lambda: jobs_mod.status(job_id)["state"] == "running",
                what="任务开始执行")

    assert jobs_mod.cancel(job_id) is True

    snap = jobs_mod.status(job_id)
    assert snap["state"] == "running", "还没真停，不能谎报已取消"
    assert snap["cancelRequested"] is True, "应能看出已请求取消"
    assert snap["message"] == "正在取消…"
    assert jobs_mod.cancel(job_id) is True, "重复取消请求应无害"

    stub_run["gate"].set()
    final = _wait_terminal(jobs_mod, job_id)
    assert final["state"] == "cancelled"
    assert final["cancelRequested"] is False, "终态不应再显示取消请求中"
    assert jobs_mod.cancel(job_id) is False, "已结束的任务不能再取消"


def test_api_cancel_running_standalone(live_jobs, jobs_mod, stub_run):
    """POST /api/jobs/<id>/cancel 受理运行中任务的取消请求。"""
    stub_run["gate"] = threading.Event()
    source = _make_audio(live_jobs["root"], "接口取消.m4a")
    job_id = jobs_mod.submit_standalone(str(live_jobs["root"]), str(source))
    _wait_until(lambda: jobs_mod.status(job_id)["state"] == "running",
                what="任务开始执行")

    status, data = _post_json(live_jobs, "/api/jobs/%s/cancel" % job_id)
    assert status == 200 and data == {"cancelled": True}

    snap = jobs_mod.status(job_id)
    assert snap["state"] == "running"
    assert snap["cancelRequested"] is True

    stub_run["gate"].set()
    assert _wait_terminal(jobs_mod, job_id)["state"] == "done"


# ===========================================================================
# 4. 重试
# ===========================================================================

def test_retry_failed_standalone_preserves_settings(jobs_mod, clean, stub_run,
                                                    project):
    """失败任务重试 → 新任务，保留语言 / 模型 / AI 总结设置。"""
    def fail_run(record):
        jobs_mod._finish(record["id"], jobs_mod.STATE_FAILED, "失败",
                         error="模拟转写失败")

    stub_run["run"] = fail_run
    old_id, _source = _submit_standalone(
        jobs_mod, project, name="要重试.m4a",
        language="en", ai_summary=True, model="small")
    assert _wait_terminal(jobs_mod, old_id)["state"] == "failed"

    stub_run["run"] = None            # 重试出来的新任务直接成功
    new_id = jobs_mod.retry_job(old_id)
    assert new_id and new_id != old_id, "重试必须产生新任务，而不是复用旧 id"
    snap = _wait_terminal(jobs_mod, new_id)

    assert snap["state"] == "done"
    assert snap["kind"] == "standalone"
    assert snap["language"] == "en", "重试应保留语言设置"
    assert snap["model"] == "small", "重试应保留模型设置"
    assert snap["aiSummary"] is True, "重试应保留 AI 总结开关"
    assert (_task_dir(project, new_id) / "audio" / "要重试.m4a").is_file()

    # 旧任务记录与目录保留（用户可能还想看失败原因），不能被重试改掉
    assert jobs_mod.status(old_id)["state"] == "failed"
    assert _task_dir(project, old_id).is_dir()
    assert _task_dir(project, new_id) != _task_dir(project, old_id)


def test_retry_interrupted_standalone_after_restart(jobs_mod, clean, stub_run,
                                                    project):
    """重启标成 interrupted 的任务可以重试，且用归档音频重新起任务。"""
    old_id, _source = _submit_standalone(jobs_mod, project,
                                         name="重启中断.m4a", language="zh")
    assert _wait_terminal(jobs_mod, old_id)["state"] == "done"

    # 模拟重启前它正在跑：篡改持久化状态 + 清空内存后 init()
    _rewrite_persisted_state(jobs_mod, project, old_id,
                             state="running", message="正在转写…",
                             endedAt="", _ended=None)
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_LOADED = False
    jobs_mod.init(str(project))
    assert jobs_mod.status(old_id)["state"] == "interrupted"

    new_id = jobs_mod.retry_job(old_id)
    assert new_id and new_id != old_id
    snap = _wait_terminal(jobs_mod, new_id)
    assert snap["state"] == "done"
    assert snap["language"] == "zh"
    assert snap["kind"] == "standalone"

    archived = _task_dir(project, new_id) / "audio" / "重启中断.m4a"
    assert archived.is_file(), "重试应基于旧任务归档的音频重新建任务"


def test_repeated_retry_creates_new_task_each_time(jobs_mod, clean, stub_run,
                                                   project):
    """重复重试同一个失败任务：每次都新建独立任务，不做去重（行为要明确）。"""
    def fail_run(record):
        jobs_mod._finish(record["id"], jobs_mod.STATE_FAILED, "失败",
                         error="模拟失败")

    stub_run["run"] = fail_run
    old_id, _source = _submit_standalone(jobs_mod, project, name="重复重试.m4a")
    assert _wait_terminal(jobs_mod, old_id)["state"] == "failed"

    stub_run["run"] = None
    new_ids = [jobs_mod.retry_job(old_id), jobs_mod.retry_job(old_id)]
    assert all(new_ids) and len(set(new_ids)) == 2
    assert old_id not in new_ids
    for job_id in new_ids:
        assert _wait_terminal(jobs_mod, job_id)["state"] == "done"

    dirs = sorted(p.name for p in
                  (project / ".cache" / "standalone").iterdir())
    assert dirs == sorted([old_id] + new_ids), \
        "每次重试都应留下自己的任务目录，实际：%r" % dirs
    assert jobs_mod.status(old_id)["state"] == "failed"


def test_retry_rejects_done_running_cancelled_and_missing(
        jobs_mod, clean, stub_run, project):
    """只有 failed / interrupted 可以重试；其余状态与不存在的 id 返回 None。"""
    done_id, _source = _submit_standalone(jobs_mod, project, name="已完成.m4a")
    assert _wait_terminal(jobs_mod, done_id)["state"] == "done"
    assert jobs_mod.retry_job(done_id) is None, "已完成任务不该能重试"
    assert jobs_mod.retry_job("job-does-not-exist") is None

    stub_run["gate"] = threading.Event()
    running_id, _ = _submit_standalone(jobs_mod, project, name="运行中.m4a")
    _wait_until(lambda: jobs_mod.status(running_id)["state"] == "running",
                what="任务进入 running")
    queued_id, _ = _submit_standalone(jobs_mod, project, name="排队中.m4a")
    assert jobs_mod.cancel(queued_id) is True
    assert jobs_mod.retry_job(running_id) is None, "运行中任务不该能重试"

    stub_run["gate"].set()
    assert _wait_terminal(jobs_mod, running_id)["state"] == "done"
    assert _wait_terminal(jobs_mod, queued_id)["state"] == "cancelled"
    assert jobs_mod.retry_job(queued_id) is None, "已取消任务不该能重试"


def test_api_retry_returns_new_task_and_rejects_done(live_jobs, jobs_mod,
                                                     stub_run):
    """POST /api/jobs/<id>/retry：失败任务返回 202 + 新 id；完成任务返回 409。"""
    def fail_run(record):
        jobs_mod._finish(record["id"], jobs_mod.STATE_FAILED, "失败",
                         error="模拟失败")

    stub_run["run"] = fail_run
    source = _make_audio(live_jobs["root"], "接口重试.m4a")
    old_id = jobs_mod.submit_standalone(str(live_jobs["root"]), str(source))
    assert _wait_terminal(jobs_mod, old_id)["state"] == "failed"

    stub_run["run"] = None
    status, data = _post_json(live_jobs, "/api/jobs/%s/retry" % old_id)
    assert status == 202, data
    new_id = data["id"]
    assert new_id != old_id
    assert _wait_terminal(jobs_mod, new_id)["state"] == "done"

    status, data = _post_json(live_jobs, "/api/jobs/%s/retry" % new_id)
    assert status == 409, "已完成任务重试应返回 409，实际：%s %r" % (status, data)
    assert "失败或中断" in data["error"]


# ===========================================================================
# 5. 删除
# ===========================================================================

def test_delete_standalone_removes_only_own_task_dir(jobs_mod, clean, stub_run,
                                                     project):
    """删除独立任务：只删自己的任务目录，课程笔记/原音频/转写一个都不能少。"""
    course_note = project / "data" / "演示课" / "notes" / "第一讲_笔记.md"
    course_audio = project / "audio" / "演示课" / "第一讲.m4a"
    course_txt = project / "transcripts" / "演示课" / "第一讲.txt"
    note_before = course_note.read_bytes()
    audio_before = course_audio.read_bytes()
    txt_before = course_txt.read_bytes()

    # 源音频放在课程音频目录（不在 .cache/uploads 下）：
    # 它不属于这个独立任务，删除任务时不能被顺手删掉。
    job_id, source = _submit_standalone(jobs_mod, project,
                                        name="独立录音.m4a",
                                        source_dir="audio/演示课")
    snap = _wait_terminal(jobs_mod, job_id)
    assert snap["state"] == "done"
    task_dir = _task_dir(project, job_id)
    assert (task_dir / "audio" / "独立录音.m4a").is_file()
    assert (task_dir / "transcripts").is_dir()
    assert (task_dir / "task.log").is_file()

    # 另一个独立任务不能被连坐删除
    other_id, _ = _submit_standalone(jobs_mod, project, name="别人的.m4a")
    assert _wait_terminal(jobs_mod, other_id)["state"] == "done"

    assert jobs_mod.delete_job(job_id) is True
    assert not task_dir.exists(), "任务目录（含归档音频/转写/日志）应被整体删除"
    assert source.is_file(), "任务不拥有的源音频绝不能被删除"
    assert _task_dir(project, other_id).is_dir(), "别的独立任务目录不能被连坐删除"

    assert course_note.read_bytes() == note_before
    assert course_audio.read_bytes() == audio_before
    assert course_txt.read_bytes() == txt_before

    with pytest.raises(KeyError):
        jobs_mod.status(job_id)
    assert job_id not in [item["id"] for item in jobs_mod.list_jobs(50)]
    payload = json.loads(Path(jobs_mod._state_path(str(project)))
                         .read_text(encoding="utf-8"))
    assert job_id not in [item["id"] for item in payload["jobs"]], \
        "删除后持久化状态里也不该有这条记录"
    assert other_id in [item["id"] for item in payload["jobs"]]
    assert jobs_mod.delete_job(job_id) is False, "重复删除应返回 False"


def test_delete_running_standalone_rejected(jobs_mod, clean, stub_run,
                                            project):
    """运行中的独立任务不能删：返回 False，记录与目录都还在。"""
    stub_run["gate"] = threading.Event()
    job_id, _source = _submit_standalone(jobs_mod, project, name="正在跑.m4a")
    _wait_until(lambda: jobs_mod.status(job_id)["state"] == "running",
                what="任务进入 running")

    assert jobs_mod.delete_job(job_id) is False
    assert jobs_mod.status(job_id)["state"] == "running"
    assert _task_dir(project, job_id).is_dir()

    stub_run["gate"].set()
    assert _wait_terminal(jobs_mod, job_id)["state"] == "done"
    assert jobs_mod.delete_job(job_id) is True


def test_delete_course_job_allowed_and_keeps_course_files(jobs_mod, clean,
                                                          stub_run, project):
    """模块 6：课程任务可删除 —— 但只删记录、专属日志、临时工作目录。

    课程笔记、原音频、转写稿是正式产物，可能被手工编辑或被别的任务共享，
    删除任务记录时一律保留。
    """
    course_audio = project / "audio" / "演示课" / "第一讲.m4a"
    course_id = jobs_mod.submit(str(project), str(course_audio), "demo")
    assert _wait_terminal(jobs_mod, course_id)["state"] == "done"

    log_path = project / "logs" / ("webui-%s.log" % course_id)
    work_dir = project / ".cache" / "audio" / "webui" / course_id
    assert log_path.is_file(), "提交时应已创建专属日志"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "normalized.m4a").write_bytes(b"derived")

    assert jobs_mod.delete_job(course_id) is True
    assert not log_path.exists(), "专属日志应随任务记录删除"
    assert not work_dir.exists(), "临时工作目录应随任务记录删除"

    # 正式产物一律保留
    assert course_audio.is_file(), "原音频不能删"
    assert (project / "data" / "演示课" / "notes" / "第一讲_笔记.md").is_file(), "课程笔记不能删"
    assert (project / "transcripts" / "演示课" / "第一讲.txt").is_file(), "转写稿不能删"

    # 记录本身确实删掉了
    with pytest.raises(KeyError):
        jobs_mod.status(course_id)


def test_api_delete_standalone_and_keeps_course_files(live_jobs, jobs_mod,
                                                      stub_run):
    """POST /api/jobs/<id>/delete：删掉记录与任务目录，课程文件毫发无伤。"""
    root = live_jobs["root"]
    note = root / "data" / "演示课" / "notes" / "第一讲_笔记.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("课程笔记\n", encoding="utf-8")
    course_audio = root / "audio" / "演示课" / "第一讲.m4a"
    course_audio.parent.mkdir(parents=True, exist_ok=True)
    course_audio.write_bytes(FAKE_M4A)
    course_txt = root / "transcripts" / "演示课" / "第一讲.txt"
    course_txt.parent.mkdir(parents=True, exist_ok=True)
    course_txt.write_text("课程转写\n", encoding="utf-8")

    job_id, source = _submit_standalone(jobs_mod, root, name="要删除.m4a",
                                        source_dir="audio/演示课")
    assert _wait_terminal(jobs_mod, job_id)["state"] == "done"
    task_dir = _task_dir(root, job_id)

    status, data = _post_json(live_jobs, "/api/jobs/%s/delete" % job_id)
    assert status == 200 and data == {"deleted": True}
    assert not task_dir.exists()
    assert source.is_file(), "课程目录里的源音频不能被任务删除"
    assert note.is_file() and course_audio.is_file() and course_txt.is_file()

    status, data = _get_json(live_jobs, "/api/jobs/%s" % job_id)
    assert status == 404, "删除后任务状态应查不到"
    assert "没有这个任务" in data["error"]

    status, data = _get_json(live_jobs, "/api/standalone")
    assert job_id not in [item["id"] for item in data["jobs"]]


# ===========================================================================
# 6. 30 天保留期与重启
# ===========================================================================

def test_status_exposes_30_day_retention(jobs_mod, clean, stub_run, project):
    """status() 暴露 expiresAt（约 30 天后），且与持久化状态一致。"""
    job_id, _source = _submit_standalone(jobs_mod, project, name="保留期.m4a")
    snap = jobs_mod.status(job_id)
    assert snap["expiresAt"], "独立任务必须带 expiresAt"

    expires = datetime.datetime.fromisoformat(snap["expiresAt"])
    remaining = (expires - datetime.datetime.now()).total_seconds()
    assert 29 * DAY < remaining <= 30 * DAY, \
        "保留期应约为 30 天，实际剩余 %.1f 天" % (remaining / DAY)
    assert _days_left(snap["expiresAt"]) == 30

    _wait_terminal(jobs_mod, job_id)
    payload = json.loads(Path(jobs_mod._state_path(str(project)))
                         .read_text(encoding="utf-8"))
    persisted = next(item for item in payload["jobs"] if item["id"] == job_id)
    assert persisted["_expiresAt"] == snap["expiresAt"], "保留期要能跨重启恢复"
    assert persisted["_kind"] == "standalone"


def test_api_standalone_triggers_expired_cleanup(live_jobs, jobs_mod,
                                                 stub_run):
    """访问独立任务列表会触发到期清理（实施记录：启动/列表访问时执行）。"""
    root = live_jobs["root"]
    source = _make_audio(root, "列表清理.m4a")
    job_id = jobs_mod.submit_standalone(str(root), str(source))
    assert _wait_terminal(jobs_mod, job_id)["state"] == "done"
    task_dir = _task_dir(root, job_id)

    past = (datetime.datetime.now() - datetime.timedelta(hours=1)) \
        .isoformat(timespec="seconds")
    with jobs_mod._LOCK:
        jobs_mod._JOBS[job_id]["_expiresAt"] = past
    jobs_mod._persist()

    status, data = _get_json(live_jobs, "/api/standalone")
    assert status == 200
    assert job_id not in [item["id"] for item in data["jobs"]], \
        "已过期任务不应再出现在列表里"
    assert not task_dir.exists()
    with pytest.raises(KeyError):
        jobs_mod.status(job_id)


def test_cleanup_expired_keeps_unexpired_removes_expired(jobs_mod, clean,
                                                         stub_run, project):
    """cleanup_expired：未过期任务保留，过期任务连记录带目录一起清掉。"""
    keep_id, _ = _submit_standalone(jobs_mod, project, name="未过期.m4a")
    old_id, _ = _submit_standalone(jobs_mod, project, name="已过期.m4a")
    assert _wait_terminal(jobs_mod, keep_id)["state"] == "done"
    assert _wait_terminal(jobs_mod, old_id)["state"] == "done"
    keep_dir = _task_dir(project, keep_id)
    old_dir = _task_dir(project, old_id)

    # 第一次清理：两个都未过期，一个都不能少
    jobs_mod.cleanup_expired(str(project))
    assert jobs_mod.status(keep_id)["state"] == "done"
    assert jobs_mod.status(old_id)["state"] == "done"
    assert keep_dir.is_dir() and old_dir.is_dir()

    # 把第二个改成"已过期"，再清理
    past = (datetime.datetime.now() - datetime.timedelta(hours=1)) \
        .isoformat(timespec="seconds")
    _rewrite_persisted_state(jobs_mod, project, old_id, _expiresAt=past)
    with jobs_mod._LOCK:
        jobs_mod._JOBS[old_id]["_expiresAt"] = past
    jobs_mod._persist()

    jobs_mod.cleanup_expired(str(project))

    with pytest.raises(KeyError):
        jobs_mod.status(old_id)
    assert not old_dir.exists(), "过期任务的目录必须被删除"
    assert jobs_mod.status(keep_id)["state"] == "done"
    assert keep_dir.is_dir(), "未过期任务不能被清理"

    payload = json.loads(Path(jobs_mod._state_path(str(project)))
                         .read_text(encoding="utf-8"))
    ids = [item["id"] for item in payload["jobs"]]
    assert keep_id in ids
    assert old_id not in ids, "过期任务必须从持久化状态里移除"


def test_cleanup_expired_purges_stale_orphan_task_dirs(jobs_mod, clean,
                                                       project):
    """没有任务记录的孤儿任务目录：目录修改时间超过 30 天才清理。"""
    stale = project / ".cache" / "standalone" / "job-orphan-stale"
    fresh = project / ".cache" / "standalone" / "job-orphan-fresh"
    (stale / "audio").mkdir(parents=True)
    (stale / "audio" / "a.m4a").write_bytes(FAKE_M4A)
    fresh.mkdir(parents=True)
    _set_old_mtime(stale)

    jobs_mod.cleanup_expired(str(project))

    assert not stale.exists(), "超过 30 天的孤儿任务目录应被清理"
    assert fresh.is_dir(), "未过期的目录必须保留"


def test_restart_marks_running_standalone_interrupted_without_rerun(
        jobs_mod, clean, stub_run, project, monkeypatch):
    """重启：running 的独立任务 → interrupted，保留设置且**绝不自动重跑**。"""
    job_id, _source = _submit_standalone(jobs_mod, project,
                                         name="重启前的任务.m4a", language="en")
    assert _wait_terminal(jobs_mod, job_id)["state"] == "done"
    started_before = list(stub_run["started"])

    # 模拟"服务重启时它还停在 running"：持久化状态改成 running
    _rewrite_persisted_state(jobs_mod, project, job_id,
                             state="running", message="正在转写…",
                             endedAt="", _ended=None)
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_LOADED = False

    calls = []
    monkeypatch.setattr(jobs_mod, "_ensure_worker",
                        lambda: calls.append("ensure_worker"))
    monkeypatch.setattr(jobs_mod._QUEUE, "put_nowait",
                        lambda item: calls.append(("enqueue", item)))
    jobs_mod.init(str(project))

    snap = jobs_mod.status(job_id)
    assert snap["state"] == "interrupted", "重启时不可能还在跑，必须标成中断"
    assert "不会自动重跑" in snap["message"]
    assert snap["kind"] == "standalone"
    assert snap["language"] == "en"
    assert jobs_mod.queue_depth() == 0, "重启恢复不能把任务重新塞进队列"
    assert calls == [], "重启恢复不能入队或启动 worker"
    assert stub_run["started"] == started_before, "重启后绝不能自动重跑（会烧 GPU/API 钱）"

    # 中断的任务同样可以提前删除（记录来自持久化状态，目录仍应被删掉）
    assert jobs_mod.delete_job(job_id) is True
    assert not _task_dir(project, job_id).exists()


# ===========================================================================
# 7. 上传暂存清理
# ===========================================================================

def test_cleanup_expired_purges_stale_uploads(jobs_mod, clean, project):
    """.cache/uploads 里超过 30 天的孤立上传文件被清理，未过期的保留。"""
    uploads = project / ".cache" / "uploads"
    stale = uploads / "孤立的旧上传.m4a"
    fresh = uploads / "新上传.m4a"
    stale.write_bytes(FAKE_M4A)
    fresh.write_bytes(FAKE_M4A)
    _set_old_mtime(stale)

    jobs_mod.cleanup_expired(str(project))

    assert not stale.exists(), "超过 30 天的孤立上传文件应被清理"
    assert fresh.is_file(), "未过期的上传文件必须保留"


# ===========================================================================
# 8. 未配置 API Key 时保留转写产物
# ===========================================================================

def test_summarize_standalone_without_api_key_keeps_transcript(
        jobs_mod, project, monkeypatch):
    """真实 ``_summarize_standalone``：没有 API Key 时明确报错，不动转写稿。"""
    task_dir = project / ".cache" / "standalone" / "job-manual"
    transcripts = task_dir / "transcripts"
    transcripts.mkdir(parents=True)
    txt = transcripts / "lecture.txt"
    original = "第一段。\n第二段。\n"
    txt.write_text(original, encoding="utf-8")
    record = {"_root": str(project), "_taskDir": str(task_dir),
              "_txtPath": str(txt)}

    _patch_no_api_key(monkeypatch, project)

    with pytest.raises(RuntimeError) as excinfo:
        jobs_mod._summarize_standalone(record, str(txt))

    assert "API Key" in str(excinfo.value), \
        "错误信息应说明是 API Key 未配置：%s" % excinfo.value
    assert txt.read_text(encoding="utf-8") == original, \
        "总结失败不能破坏已经产出的转写稿"
    assert not (task_dir / "summary.md").exists(), "失败时不能留下半成品总结"


def test_real_pipeline_ai_summary_without_key_keeps_outputs(jobs_mod, clean,
                                                            project, monkeypatch):
    """真实 ``_run_job`` 的 standalone 分支：总结因无 Key 失败，转写产物仍登记。

    与上面的纯 mock 版本互补：这里跑真实分支代码（只 mock 子进程启动点），
    用来钉住"先登记转写产物、再调用总结"的顺序 —— 顺序反了失败任务就不可导出了。
    """
    def fake_probe(record, python_exe, src_dir):
        return {"volumeDb": None, "duration": "", "sampleRate": ""}

    def fake_prepare(record, python_exe, src_dir):
        return record["_audioPath"]

    def fake_run_command(record, cmd, timeout_sec, label):
        assert label == "转写"
        _write_transcripts(jobs_mod, record)
        return 0

    monkeypatch.setattr(jobs_mod, "_probe_audio", fake_probe)
    monkeypatch.setattr(jobs_mod, "_prepare_audio", fake_prepare)
    monkeypatch.setattr(jobs_mod, "_run_command", fake_run_command)
    _patch_no_api_key(monkeypatch, project)

    job_id, _source = _submit_standalone(jobs_mod, project,
                                         name="无Key总结.m4a", ai_summary=True)
    snap = _wait_terminal(jobs_mod, job_id)

    assert snap["state"] == "failed", snap["error"]
    assert "API Key" in snap["error"], "失败原因应指向未配置 API Key"
    assert set(snap["outputs"]) == {"transcript", "srt", "json"}, \
        "真实代码在总结失败前就应该把转写产物登记进 outputs"
    for rel in snap["outputs"].values():
        assert (project / rel).is_file(), "登记的转写产物必须真实存在"
    assert not (_task_dir(project, job_id) / "summary.md").exists()


def test_ai_summary_failure_keeps_transcripts_exportable(live_jobs, jobs_mod,
                                                         stub_run):
    """AI 总结失败 → 任务 failed，但转写产物仍可导出（这是关键兜底）。"""
    def transcribe_then_summarize_fail(record):
        _write_transcripts(jobs_mod, record)
        # 真实 _summarize_standalone 在未配置 Key 时抛的就是这句话
        raise RuntimeError("尚未配置 DeepSeek API Key；可关闭 AI 总结后仅获取转写稿")

    stub_run["run"] = transcribe_then_summarize_fail
    root = live_jobs["root"]
    source = _make_audio(root, "总结失败.m4a")
    job_id = jobs_mod.submit_standalone(str(root), str(source), ai_summary=True)

    snap = _wait_terminal(jobs_mod, job_id)
    assert snap["state"] == "failed"
    assert "API Key" in snap["error"]
    assert snap["aiSummary"] is True
    assert set(snap["outputs"]) == {"transcript", "srt", "json"}, \
        "总结失败不能把已有转写产物一起丢掉"

    with _export_zip(live_jobs, job_id) as bundle:
        names = set(bundle.namelist())
        assert "结果/转写稿.txt" in names
        assert "结果/字幕.srt" in names
        assert "结果/时间戳.json" in names
        assert "结果/AI总结.md" not in names, "失败的总结不能出现在导出包里"
        manifest = json.loads(bundle.read("任务信息.json").decode("utf-8"))
        assert manifest["state"] == "failed"
        assert manifest["taskId"] == job_id
        assert set(manifest["files"]) == {"转写稿.txt", "字幕.srt", "时间戳.json"}


def test_export_only_contains_registered_outputs(live_jobs, jobs_mod,
                                                 stub_run):
    """导出包只含登记产物：不含原始音频/技术日志；未开启 AI 总结就没有总结。"""
    def write_outputs_and_done(record):
        _write_transcripts(jobs_mod, record)
        jobs_mod._finish(record["id"], jobs_mod.STATE_DONE, "完成")

    stub_run["run"] = write_outputs_and_done
    root = live_jobs["root"]
    source = _make_audio(root, "导出测试.m4a")
    job_id = jobs_mod.submit_standalone(str(root), str(source), ai_summary=False)
    snap = _wait_terminal(jobs_mod, job_id)

    assert snap["state"] == "done"
    assert snap["aiSummary"] is False
    assert set(snap["outputs"]) == {"transcript", "srt", "json"}

    with _export_zip(live_jobs, job_id) as bundle:
        names = set(bundle.namelist())
        assert names == {"结果/转写稿.txt", "结果/字幕.srt",
                         "结果/时间戳.json", "任务信息.json"}
        assert not any(name.endswith(".m4a") for name in names), \
            "导出包绝不能含原始音频"
        assert not any("task.log" in name for name in names), \
            "导出包绝不能含技术日志"
        manifest = json.loads(bundle.read("任务信息.json").decode("utf-8"))
        assert manifest["state"] == "done"
        assert "AI总结.md" not in manifest["files"], "未开启 AI 总结时不该有总结文件"
        assert "不包含原始音频或技术日志" in manifest["note"]

    # 下载接口只认任务登记过的产物
    status, data = _http_get(
        live_jobs, "/api/jobs/%s/download?file=transcript" % job_id)
    assert status == 200
    expected = (root / snap["outputs"]["transcript"]).read_bytes()
    assert data == expected

    status, data = _get_json(
        live_jobs, "/api/jobs/%s/download?file=note" % job_id)
    assert status == 404, "未登记的产物类型不能被下载"
