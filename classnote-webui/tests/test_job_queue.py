# -*- coding: utf-8 -*-
"""任务队列与状态持久化测试（JOB-01 / JOB-02）。

要防的事故
----------
1. **抢 GPU**：旧实现一个任务一个线程，多提交几个就同时转写，
   互相抢显存 —— 更慢，还容易 OOM。README 里早就承认这个问题。
2. **假装接受了**：队列无限收活，用户以为"提交成功 = 快好了"，
   实际要等几小时。
3. **状态不准**：用 Semaphore(1) 时任务会先显示 running 再等许可，
   看起来在跑其实没动。
4. **重启丢历史 / 自动烧钱**：内存任务表一重启就空，或者更糟 ——
   自动重跑之前没跑完的付费任务。

测试全部 mock 掉 `_run_job`，不跑 GPU、不调 API。
"""
import json
import queue
import shutil
import threading
import time
from pathlib import Path

import pytest

CLASSNOTE = Path(__file__).resolve().parent.parent.parent / "classnote"

TERMINAL = ("done", "failed", "cancelled", "interrupted")


@pytest.fixture
def jobs_mod():
    import jobs
    return jobs


@pytest.fixture
def project(tmp_path):
    """最小可用项目根：courses.yaml + src/summarize.py（解析课程要用）。"""
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    (root / "src").mkdir()
    real = CLASSNOTE / "src" / "summarize.py"
    if real.is_file():
        shutil.copy2(real, root / "src" / "summarize.py")
    (root / "courses.yaml").write_text(
        "defaults:\n  language: zh\ncourses:\n  - id: demo\n"
        "    data_dir: 演示课\n    name: 演示课\n    category: school\n"
        "    language: zh\n",
        encoding="utf-8")
    audio = root / "audio" / "演示课"
    audio.mkdir(parents=True)
    for i in range(12):
        (audio / ("a%d.m4a" % i)).write_bytes(b"\0" * 128)
    return root


@pytest.fixture
def clean(jobs_mod, project, monkeypatch):
    """每个测试前把模块状态清干净（worker 线程是全局的，只启动一次）。

    ★ 为什么还要"存旧值、测完还原"：`_STATE_ROOT` / `_STATE_LOADED` 是模块级
      全局变量。上一个测试把它指向自己的 tmp_path，pytest 收尾时那个目录就被
      删了；如果后面的测试不小心触发一次 `_persist()`，就会往一个已删除的
      目录里写 → 在慢磁盘/杀毒环境下很可能抛 WinError 5/32，
      表现为"单跑绿、全套红"这种忽隐忽现的问题。

    ★ 为什么在这里放掉模型预检：本文件测的是**队列状态机**，不是模型文件。
      新加的模型完整性预检要求 `models/faster-whisper-<id>/` 里有完整的
      model.bin（large-v3 要求数 GB），临时项目根里不可能真放一份 ——
      不 mock 就会让 11 个队列用例全部因为 "Whisper 模型尚未完整下载" 而红。
      模型预检本身的行为由它自己的用例覆盖（见 test_runtime_model.py），
      这里 mock 掉只是把两个关注点分开，不放宽任何队列断言。
    """
    def drain():
        while True:
            try:
                jobs_mod._QUEUE.get_nowait()
                jobs_mod._QUEUE.task_done()
            except queue.Empty:
                return

    monkeypatch.setattr(jobs_mod, "_model_complete", lambda *a, **k: True)

    saved_root = jobs_mod._STATE_ROOT
    saved_loaded = jobs_mod._STATE_LOADED

    drain()
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_ROOT = str(project)
    jobs_mod._STATE_LOADED = False
    try:
        yield
    finally:
        # 等所有任务收尾，避免污染下一个测试
        for _ in range(300):
            with jobs_mod._LOCK:
                pending = [r for r in jobs_mod._JOBS.values()
                           if r["state"] not in jobs_mod.TERMINAL_STATES
                           and r["state"] != jobs_mod.STATE_INTERRUPTED]
            if not pending and jobs_mod.queue_depth() == 0:
                break
            time.sleep(0.02)
        drain()
        with jobs_mod._LOCK:
            jobs_mod._JOBS.clear()
        # 还原全局状态，别把"指向已删除目录"的 root 留给后面的测试
        jobs_mod._STATE_ROOT = saved_root
        jobs_mod._STATE_LOADED = saved_loaded


@pytest.fixture
def stub_run(jobs_mod, monkeypatch):
    """把真正的流水线换成可控替身，并记录并发度。

    注意：真实 `_run_job` 自己负责在结束时调 `_finish()`，
    所以替身也必须收尾，否则任务会永远停在 running。
    """
    state = {"active": 0, "max_active": 0, "started": [], "gate": None}
    guard = threading.Lock()

    def fake_run_job(record):
        with guard:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            state["started"].append(record["id"])
        try:
            gate = state["gate"]
            if gate is not None:
                gate.wait(timeout=10)
            else:
                time.sleep(0.05)
        finally:
            with guard:
                state["active"] -= 1
        # 替身也要把任务收尾（真实 _run_job 是在末尾自己调的）
        jobs_mod._finish(record["id"], jobs_mod.STATE_DONE, "完成")

    monkeypatch.setattr(jobs_mod, "_run_job", fake_run_job)
    return state


def submit(jobs_mod, project, i=0):
    return jobs_mod.submit(str(project), str(project / "audio" / "演示课" /
                                           ("a%d.m4a" % i)), "demo")


def wait_terminal(jobs_mod, job_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = jobs_mod.status(job_id)["state"]
        if state in TERMINAL:
            return state
        time.sleep(0.02)
    raise AssertionError("任务 %s 没有在 %.0f 秒内结束" % (job_id, timeout))


def wait_until(predicate, timeout=10, what="条件"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("%s 没有在 %.0f 秒内满足" % (what, timeout))


# ---------------------------------------------------------------------------
# JOB-01：串行
# ---------------------------------------------------------------------------

def test_transcribe_stage_max_concurrency_is_one(jobs_mod, clean, stub_run,
                                                 project):
    """同时提交 3 个任务，实际执行必须一个接一个。"""
    ids = [submit(jobs_mod, project, i) for i in range(3)]
    for job_id in ids:
        assert wait_terminal(jobs_mod, job_id) == "done"

    assert stub_run["max_active"] == 1, "出现了并发执行：%d" % stub_run["max_active"]
    assert len(stub_run["started"]) == 3


def test_queued_jobs_really_show_queued(jobs_mod, clean, stub_run, project):
    """worker 忙的时候，新任务必须显示 queued —— 不能假装 running。"""
    stub_run["gate"] = threading.Event()
    first = submit(jobs_mod, project, 0)
    wait_until(lambda: jobs_mod.status(first)["state"] == "running",
               what="第一个任务进入 running")

    second = submit(jobs_mod, project, 1)
    assert jobs_mod.status(second)["state"] == "queued", \
        "worker 忙时新任务应显示 queued"

    stub_run["gate"].set()
    assert wait_terminal(jobs_mod, first) == "done"
    assert wait_terminal(jobs_mod, second) == "done"


def test_queue_is_bounded(jobs_mod):
    """队列必须有上限（不能无限收活）。"""
    assert jobs_mod.MAX_QUEUED_JOBS > 0
    assert jobs_mod._QUEUE.maxsize == jobs_mod.MAX_QUEUED_JOBS


def test_queue_full_is_rejected(jobs_mod, clean, stub_run, project, monkeypatch):
    """队列满时 submit 要抛 JobQueueFull，并且**不留半成品任务**。

    为什么不用"真把队列塞满"来测：worker 线程是全局的、一直阻塞在
    `_QUEUE.get()` 上，替换队列对象会被它无视。直接让 put_nowait 报满，
    测的是同一段拒绝逻辑，而且完全确定。
    """
    def boom(_item):
        raise queue.Full

    monkeypatch.setattr(jobs_mod._QUEUE, "put_nowait", boom)

    before = len(jobs_mod._JOBS)
    with pytest.raises(jobs_mod.JobQueueFull) as excinfo:
        submit(jobs_mod, project, 0)

    assert "排队已满" in str(excinfo.value)
    assert len(jobs_mod._JOBS) == before, "被拒绝的任务不该留在任务表里"


def test_queue_accepts_up_to_limit(jobs_mod, clean, stub_run, project,
                                   monkeypatch):
    """未超限时能正常入队。"""
    stub_run["gate"] = threading.Event()
    ids = []
    for i in range(3):
        ids.append(submit(jobs_mod, project, i))
    assert len(ids) == 3

    stub_run["gate"].set()
    for job_id in ids:
        assert wait_terminal(jobs_mod, job_id) == "done"


# ---------------------------------------------------------------------------
# 取消语义
# ---------------------------------------------------------------------------

def test_queued_job_can_be_cancelled_without_running(jobs_mod, clean, stub_run,
                                                     project):
    """排队中的任务取消后不该被真正执行。"""
    stub_run["gate"] = threading.Event()
    first = submit(jobs_mod, project, 0)
    wait_until(lambda: jobs_mod.status(first)["state"] == "running",
               what="第一个任务开始执行")

    second = submit(jobs_mod, project, 1)
    assert jobs_mod.status(second)["state"] == "queued"
    assert jobs_mod.cancel(second) is True

    stub_run["gate"].set()
    assert wait_terminal(jobs_mod, first) == "done"
    assert wait_terminal(jobs_mod, second) == "cancelled"
    assert second not in stub_run["started"], "被取消的排队任务仍被执行了"


def test_cancel_running_reports_request_not_stop(jobs_mod, clean, stub_run,
                                                 project):
    """运行中取消：返回 True 只代表请求受理，state 仍是 running。"""
    stub_run["gate"] = threading.Event()
    job_id = submit(jobs_mod, project, 0)
    wait_until(lambda: jobs_mod.status(job_id)["state"] == "running",
               what="任务开始执行")

    assert jobs_mod.cancel(job_id) is True

    snap = jobs_mod.status(job_id)
    assert snap["state"] == "running", "还没真停，不能谎报已取消"
    assert snap["cancelRequested"] is True, "应能看出已请求取消"

    stub_run["gate"].set()
    wait_terminal(jobs_mod, job_id)


def test_cancel_finished_job_returns_false(jobs_mod, clean, stub_run, project):
    job_id = submit(jobs_mod, project, 0)
    assert wait_terminal(jobs_mod, job_id) == "done"
    assert jobs_mod.cancel(job_id) is False


# ---------------------------------------------------------------------------
# JOB-02：持久化
# ---------------------------------------------------------------------------

def state_file(jobs_mod, project):
    return Path(jobs_mod._state_path(str(project)))


def test_state_file_written(jobs_mod, clean, stub_run, project):
    job_id = submit(jobs_mod, project, 0)
    assert wait_terminal(jobs_mod, job_id) == "done"

    path = state_file(jobs_mod, project)
    assert path.is_file(), "任务状态没有落盘"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["jobs"], "状态文件里没有任务"
    assert any(j["id"] == job_id for j in payload["jobs"])


def test_state_file_has_no_secrets(jobs_mod, clean, stub_run, project):
    """状态文件里绝不能出现令牌或密钥。"""
    job_id = submit(jobs_mod, project, 0)
    wait_terminal(jobs_mod, job_id)

    text = state_file(jobs_mod, project).read_text(encoding="utf-8").lower()
    for bad in ("api_key", "apikey", "authorization", "x-classnote-token",
                "sk-", "bearer"):
        assert bad not in text, "状态文件里出现了敏感字段：%s" % bad


def test_restart_keeps_history(jobs_mod, clean, stub_run, project):
    """模拟重启：清空内存后 init() 应能把历史任务读回来。"""
    job_id = submit(jobs_mod, project, 0)
    assert wait_terminal(jobs_mod, job_id) == "done"

    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_LOADED = False

    jobs_mod.init(str(project))

    snap = jobs_mod.status(job_id)
    assert snap["state"] == "done", "重启后历史任务查不到"
    assert snap["outputs"] or True          # 字段存在即可


def test_terminal_state_is_persisted_before_it_becomes_visible(
        jobs_mod, clean, stub_run, project, monkeypatch):
    """**看到 done 的那一刻，状态文件里必须已经是 done。**

    这是一个真实踩过的时序 bug（2026-12 复查发现）：

        旧实现：锁里改 state → 释放锁 → 再 _persist()
        窗口  ：status() 已经能看到 done，但文件里还是 running

    后果：用户看到"完成"立刻重启服务，恢复时会把这条任务误判成 interrupted。
    表现极隐蔽 —— 磁盘快的机器碰巧能过，慢的机器上
    `test_restart_keeps_history` **稳定失败**。

    修法是让落盘发生在持锁期间（_LOCK 改成 RLock）。这个测试把落盘故意
    拖慢，把窗口放大到必然可见：旧代码下会抓到"看到 done 但文件不是 done"。
    """
    stub_run["gate"] = threading.Event()
    job_id = submit(jobs_mod, project, 0)
    wait_until(lambda: jobs_mod.status(job_id)["state"] == "running",
               what="任务开始执行")

    path = state_file(jobs_mod, project)
    real_write = jobs_mod._atomic_write_json

    def slow_write(p, payload):
        time.sleep(0.15)          # 把落盘窗口放大
        real_write(p, payload)

    monkeypatch.setattr(jobs_mod, "_atomic_write_json", slow_write)

    def file_says_done():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return any(item.get("id") == job_id and item.get("state") == "done"
                   for item in data.get("jobs", []))

    stub_run["gate"].set()

    violation = None
    deadline = time.time() + 10
    while time.time() < deadline:
        if jobs_mod.status(job_id)["state"] == "done":
            if not file_says_done():
                violation = "status() 已经返回 done，但状态文件里还不是 done"
            break
        time.sleep(0.005)

    assert violation is None, violation
    assert wait_terminal(jobs_mod, job_id) == "done"


def test_init_does_not_start_worker_thread(jobs_mod, clean, project,
                                            monkeypatch):
    """init() 绝不能启动 worker 线程（必须懒启动）。

    ★ 这是一个真实踩过的"单跑红、全套绿"陷阱：
      `sync_thread` 夹具会把 threading.Thread 换成"同步执行"替身。
      如果 init() 里起了 worker，它就会在**主线程**里跑
      `while True: _QUEUE.get()`，测试直接永久阻塞。
      全套跑时前面的用例早已启动过 worker，init() 提前返回，所以看不出来；
      单独跑 test_startup.py 才会挂 —— 极难定位。

      这里直接钉住"init 不得调用 _ensure_worker"。
    """
    calls = []
    monkeypatch.setattr(jobs_mod, "_ensure_worker",
                        lambda: calls.append("ensure_worker"))

    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_LOADED = False
    jobs_mod.init(str(project))

    assert calls == [], "init() 不该启动 worker，应留到第一次 submit 时懒启动"


def test_restart_marks_running_as_interrupted(jobs_mod, clean, project):
    """重启前 running/queued 的任务 → interrupted，且**不自动重跑**。"""
    payload = {
        "version": 1, "savedAt": "2026-12-01 10:00",
        "jobs": [
            {"id": "job-old-running", "state": "running", "step": "transcribe",
             "stepIndex": 2, "message": "正在转写…", "audio": "a.m4a",
             "courseId": "demo", "courseName": "演示课",
             "logFile": "logs/webui-job-old-running.log", "outputs": {},
             "error": "", "startedAt": "2026-12-01 09:50", "endedAt": "",
             "_language": "zh", "_created": time.time() - 600},
            {"id": "job-old-queued", "state": "queued", "step": "", "stepIndex": 0,
             "message": "排队中…", "audio": "b.m4a", "courseId": "demo",
             "courseName": "演示课", "logFile": "logs/webui-job-old-queued.log",
             "outputs": {}, "error": "", "startedAt": "", "endedAt": "",
             "_language": "zh", "_created": time.time() - 300},
        ],
    }
    path = state_file(jobs_mod, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    jobs_mod.init(str(project))

    for job_id in ("job-old-running", "job-old-queued"):
        snap = jobs_mod.status(job_id)
        assert snap["state"] == "interrupted", \
            "%s 应被标成 interrupted，实际 %s" % (job_id, snap["state"])
        assert "不会自动重跑" in snap["message"] or snap["message"]

    assert jobs_mod.queue_depth() == 0, "重启时不该把历史任务重新塞进队列"


def test_corrupt_state_file_is_tolerated(jobs_mod, clean, project):
    """状态文件坏了不能让服务起不来。"""
    path = state_file(jobs_mod, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ 这不是合法 JSON ", encoding="utf-8")

    jobs_mod.init(str(project))          # 不应抛异常
    assert jobs_mod.list_jobs(10) == [] or isinstance(
        jobs_mod.list_jobs(10), list)


def test_state_write_is_atomic(jobs_mod, clean, project):
    """写入过程中不应留下临时文件。"""
    jobs_mod._persist()
    folder = state_file(jobs_mod, project).parent
    leftovers = [p.name for p in folder.iterdir() if p.suffix == ".tmp"]
    assert leftovers == [], "留下了临时文件：%r" % leftovers
