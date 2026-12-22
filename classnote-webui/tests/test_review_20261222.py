# -*- coding: utf-8 -*-
"""2026-12-22 审查修复的回归测试（对应《classnote-本轮审查修复建议.md》）。

1. 笔记路径校验：
   - 驱动器相对路径（`C:foo.md`、课程名 `C:foo`）、绝对路径、冒号/ADS、父目录穿越、
     分隔符 → `_note_path` / `rename_note_title` / `reorder_notes` 一律拒绝；
   - 课程目录、notes 目录、data 目录、顺序文件是符号链接 / NTFS Junction → 拒绝/忽略；
   - 拒绝时原文件与项目外文件都不改变；正常中文课程名/标题/排序仍可用。
2. `_persist` 写入顺序：
   - 可控线程交错：旧快照不能在「新快照已写」之后落盘；
   - 并发多线程持久化后最终文件包含全部最新任务，重启恢复正确；
   - `_finish` 等地持锁调用 `_persist` 不死锁；写失败不改坏旧状态、锁正常释放。
"""
import json
import os
import queue
import shutil
import stat
import subprocess
import threading
import time
import types
import urllib.parse
from pathlib import Path

import pytest

from http_helpers import host_header, json_post_headers, raw_request

COURSE = "安全教育"
CLASSNOTE = Path(__file__).resolve().parent.parent.parent / "classnote"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _make_junction(link, target):
    """建 NTFS 目录联接（普通用户可建）。失败返回 False（测试 skip）。"""
    os.makedirs(os.path.dirname(os.path.abspath(str(link))), exist_ok=True)
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True)
    return r.returncode == 0


def _remove_junction(link):
    if os.path.isdir(str(link)):
        subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True)


def _note_text(title="第一讲", lecture="第一讲", body="正文"):
    return ("---\n课程: %s\n讲次: %s\n来源: 第一讲.txt\n---\n\n# %s\n\n%s\n"
            % (COURSE, lecture, title, body))


@pytest.fixture
def project(tmp_path, server):
    root = tmp_path / "classnote"
    for c in (COURSE, "军事理论"):
        (root / "data" / c / "notes").mkdir(parents=True)
    (root / "data" / COURSE / "notes" / "第一讲_笔记.md").write_text(
        _note_text(), encoding="utf-8")
    (root / "data" / COURSE / "notes" / "第二讲_笔记.md").write_text(
        _note_text("第二讲", "第二讲", "第二讲正文"), encoding="utf-8")
    (root / "prompts" / "courses").mkdir(parents=True)
    return root


# ===========================================================================
# 1. 笔记路径校验
# ===========================================================================

@pytest.mark.parametrize("course,filename", [
    ("x", "C:foo.md"),                 # 驱动器相对路径的文件名
    ("C:foo", "bar.md"),               # 驱动器相对路径的课程名
    ("C:\\evil", "bar.md"),            # 绝对路径（带反斜杠）的课程名
    (COURSE, "C:\\evil.md"),           # 绝对路径的文件名
    (COURSE, "/evil.md"),              # 根路径文件名（POSIX 风格）
    (COURSE, "\\\\server\\share\\x.md"),   # UNC 路径
    (COURSE, "a:stream.md"),           # NTFS 备用数据流写法（冒号）
    (COURSE, "..\\evil.md"),           # 父目录穿越
    (COURSE, "../evil.md"),
    (COURSE, "sub/x.md"),              # 分隔符
    (COURSE, "sub\\x.md"),
    (COURSE, "x.txt"),                 # 非 .md
    (COURSE, ".hidden.md"),            # 隐藏名
    (COURSE, "a..b.md"),
    ("..", "a.md"),
    (".", "a.md"),
    ("", "a.md"),
    (COURSE, ""),
    (None, "a.md"),
    (COURSE, None),
])
def test_note_path_rejects_unsafe_course_and_filename(project, server, course,
                                                       filename):
    with pytest.raises(ValueError):
        server._note_path(str(project), course, filename)


def test_note_path_accepts_normal_chinese_names(project, server):
    p = server._note_path(str(project), COURSE, "第一讲_笔记.md")
    assert Path(p) == project / "data" / COURSE / "notes" / "第一讲_笔记.md"
    # 带数字/连字符/中文的常见命名
    p2 = server._note_path(str(project), COURSE, "安全教育2-1_笔记.md")
    assert Path(p2).parent == project / "data" / COURSE / "notes"
    # read_note 正常可用
    note = server.read_note(str(project), COURSE, "第一讲_笔记.md")
    assert note["title"] == "第一讲"


def test_rename_rejects_drive_relative_and_path_like_names(project, server):
    note_path = project / "data" / COURSE / "notes" / "第一讲_笔记.md"
    before = note_path.read_bytes()
    outside = project.parent / "outside_target.md"
    outside.write_text("# 外部文件\n", encoding="utf-8")

    bad_calls = [
        ("C:foo", "bar.md"),
        (COURSE, "C:foo.md"),
        (COURSE, "C:\\evil.md"),
        (COURSE, str(outside)),
        (COURSE, "../outside_target.md"),
        ("..\\evil", "第一讲_笔记.md"),
        ("", "第一讲_笔记.md"),
    ]
    for course, filename in bad_calls:
        with pytest.raises(ValueError):
            server.rename_note_title(str(project), course, filename, "新标题")

    assert note_path.read_bytes() == before, "被拒绝的改名不能改到原文件"
    assert outside.read_text(encoding="utf-8") == "# 外部文件\n", "项目外文件不能被碰"
    # 目录里不能多出东西
    assert sorted(p.name for p in (project / "data" / COURSE / "notes").iterdir()) == \
        ["第一讲_笔记.md", "第二讲_笔记.md"]


def test_reorder_rejects_drive_relative_course_and_filenames(project, server):
    notes_dir = project / "data" / COURSE / "notes"
    before = sorted(p.name for p in notes_dir.iterdir())
    order_file = project / "data" / COURSE / ".note-order.json"

    for course in ("C:foo", "C:\\evil", "../evil", "", "a:b"):
        with pytest.raises(ValueError):
            server.reorder_notes(str(project), course, [])
    for bad in ("C:evil.md", "/abs.md", "a:stream.md", "../evil.md", "sub/x.md",
                "..\\evil.md", "x.txt", 123, None):
        with pytest.raises(ValueError):
            server.reorder_notes(str(project), COURSE, ["第一讲_笔记.md", bad])

    assert not order_file.exists(), "被拒绝的排序不能写顺序文件"
    assert sorted(p.name for p in notes_dir.iterdir()) == before


# ---- junction / 符号链接 -------------------------------------------------

def test_junction_course_dir_is_rejected(project, server, tmp_path):
    """`data/<课程>` 是指向项目外的 Junction：读写/排序/改名/列出都必须拒绝。"""
    outside = tmp_path / "outside_course"
    (outside / "notes").mkdir(parents=True)
    ext = outside / "notes" / "外部_笔记.md"
    ext.write_text(_note_text("外部笔记"), encoding="utf-8")
    link = project / "data" / "入侵课"
    try:
        if not _make_junction(link, outside):
            pytest.skip("本环境不能创建 NTFS Junction")
        with pytest.raises(ValueError):
            server._note_path(str(project), "入侵课", "外部_笔记.md")
        with pytest.raises(ValueError):
            server.read_note(str(project), "入侵课", "外部_笔记.md")
        with pytest.raises(ValueError):
            server.rename_note_title(str(project), "入侵课", "外部_笔记.md", "被改名")
        with pytest.raises(ValueError):
            server.reorder_notes(str(project), "入侵课", ["外部_笔记.md"])
        names = [c["name"] for c in server.list_courses(str(project))]
        assert "入侵课" not in names, "Junction 目录不能当成课程列出"
        assert ext.read_text(encoding="utf-8") == _note_text("外部笔记"), \
            "项目外文件不能被改"
        assert not (outside / ".note-order.json").exists()
    finally:
        _remove_junction(link)


def test_junction_notes_dir_is_rejected(project, server, tmp_path):
    """`data/<课程>/notes` 是 Junction：不读/不写/不列其中的外部笔记。"""
    course_dir = project / "data" / "军事理论"
    outside = tmp_path / "outside_notes"
    outside.mkdir()
    ext = outside / "外部_笔记.md"
    ext.write_text(_note_text("外部笔记"), encoding="utf-8")
    link = course_dir / "notes"
    try:
        if link.is_dir():
            os.rmdir(link)               # 夹具预建的空 notes 目录要先让位给 Junction
        if not _make_junction(link, outside):
            pytest.skip("本环境不能创建 NTFS Junction")
        with pytest.raises(ValueError):
            server._note_path(str(project), "军事理论", "外部_笔记.md")
        with pytest.raises(ValueError):
            server.read_note(str(project), "军事理论", "外部_笔记.md")
        with pytest.raises(ValueError):
            server.rename_note_title(str(project), "军事理论", "外部_笔记.md", "被改名")
        with pytest.raises(ValueError):
            server.reorder_notes(str(project), "军事理论", ["外部_笔记.md"])
        courses = {c["name"]: c for c in server.list_courses(str(project))}
        assert "军事理论" in courses
        assert [n["file"] for n in courses["军事理论"]["notes"]] == [], \
            "Junction 里的笔记不能出现在列表里"
        assert ext.read_text(encoding="utf-8") == _note_text("外部笔记")
    finally:
        _remove_junction(link)


def test_junction_data_dir_is_rejected(project, server, tmp_path):
    """`data/` 本身是 Junction：全部拒绝/不列出（不沿链接读项目外数据）。"""
    root2 = tmp_path / "proj2"
    root2.mkdir()
    outside = tmp_path / "outside_data"
    (outside / COURSE / "notes").mkdir(parents=True)
    ext = outside / COURSE / "notes" / "外部_笔记.md"
    ext.write_text(_note_text("外部笔记"), encoding="utf-8")
    link = root2 / "data"
    try:
        if not _make_junction(link, outside):
            pytest.skip("本环境不能创建 NTFS Junction")
        assert server.list_courses(str(root2)) == []
        with pytest.raises(ValueError):
            server._note_path(str(root2), COURSE, "外部_笔记.md")
        with pytest.raises(ValueError):
            server.read_note(str(root2), COURSE, "外部_笔记.md")
        with pytest.raises(ValueError):
            server.rename_note_title(str(root2), COURSE, "外部_笔记.md", "被改名")
        with pytest.raises(ValueError):
            server.reorder_notes(str(root2), COURSE, ["外部_笔记.md"])
        assert ext.read_text(encoding="utf-8") == _note_text("外部笔记")
        assert not (outside / COURSE / ".note-order.json").exists()
    finally:
        _remove_junction(link)


def test_junction_order_file_is_rejected(project, server, tmp_path):
    """`.note-order.json` 被换成 Junction：读取忽略、写入拒绝、不碰链接目标。"""
    course_dir = project / "data" / COURSE
    outside = tmp_path / "outside_order"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    link = course_dir / ".note-order.json"
    try:
        if not _make_junction(link, outside):
            pytest.skip("本环境不能创建 NTFS Junction")
        assert server.read_note_order(str(course_dir)) == []
        # 列表仍按默认顺序（不会因为链接文件而乱序/报错）
        by_name = {c["name"]: c for c in server.list_courses(str(project))}
        assert [n["file"] for n in by_name[COURSE]["notes"]] == \
            ["第一讲_笔记.md", "第二讲_笔记.md"]
        with pytest.raises(ValueError):
            server.reorder_notes(str(project), COURSE,
                                 ["第二讲_笔记.md", "第一讲_笔记.md"])
        assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
        assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"], \
            "不能往 Junction 目标里写东西"
    finally:
        _remove_junction(link)


# ---- HTTP 层 -------------------------------------------------------------

def _seed_live(live, filename="第一讲_笔记.md", text=None):
    notes = Path(live["root"]) / "data" / COURSE / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    p = notes / filename
    p.write_text(text if text is not None else _note_text(), encoding="utf-8")
    return p


def _post(live, path, payload):
    headers = json_post_headers(live["port"], token=live["token"])
    return raw_request(live["port"], "POST", path, headers,
                       json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def test_http_note_api_rejects_unsafe_paths(live):
    note = _seed_live(live)
    before = note.read_bytes()
    q_course = urllib.parse.quote(COURSE)
    q_file = urllib.parse.quote("第一讲_笔记.md")

    cases = [
        ("GET", "/api/note?course=%s&file=%s" % (q_course, urllib.parse.quote("C:evil.md"))),
        ("GET", "/api/note?course=%s&file=%s" % (urllib.parse.quote("C:evil"), q_file)),
        ("GET", "/api/note?course=%s&file=%s" % (q_course, urllib.parse.quote("../evil.md"))),
    ]
    for _method, path in cases:
        st, _body = raw_request(live["port"], "GET", path, host_header(live["port"]))
        assert st == 400, "%s 应 400，实际 %s" % (path, st)

    for payload in (
        {"course": COURSE, "file": "C:evil.md", "title": "x"},
        {"course": "C:evil", "file": "第一讲_笔记.md", "title": "x"},
        {"course": COURSE, "file": "../evil.md", "title": "x"},
    ):
        st, body = _post(live, "/api/notes/rename", payload)
        assert st == 400, body

    for payload in (
        {"course": "C:evil", "files": ["第一讲_笔记.md"]},
        {"course": COURSE, "files": ["C:evil.md"]},
        {"course": COURSE, "files": ["../evil.md"]},
    ):
        st, body = _post(live, "/api/notes/reorder", payload)
        assert st == 400, body

    assert note.read_bytes() == before, "被拒绝的请求不能改原文件"
    assert not (Path(live["root"]) / "data" / COURSE / ".note-order.json").exists()


# ===========================================================================
# 2. `_persist` 写入顺序
# ===========================================================================

@pytest.fixture
def jobs_mod():
    import jobs
    return jobs


def _rec(jobs_mod, root, job_id, state="done", **extra):
    now = time.time()
    rec = {
        "id": job_id, "state": state, "step": "", "stepIndex": 0,
        "message": "", "audio": "第一讲.m4a", "courseId": "demo",
        "courseName": "演示课", "logFile": "logs/webui-%s.log" % job_id,
        "outputs": {}, "error": "", "startedAt": "", "endedAt": "",
        "_root": str(root), "_logAbs": "",
        "_created": now, "_started": None, "_ended": None,
        "_cancel": threading.Event(), "_proc": None,
        "_language": "zh", "_model": "large-v3", "_partial": False,
        "_kind": "course", "_aiSummary": False, "_expiresAt": "",
        "_taskDir": "", "_audioRel": "", "_updated": now,
        "_audioPath": "", "_crafted": True,
    }
    rec.update(extra)
    return rec


@pytest.fixture
def clean(jobs_mod, tmp_path, monkeypatch):
    root = tmp_path / "jobproj"
    for sub in ("data/演示课/notes", "audio/演示课", "transcripts/演示课", "logs",
                ".cache/webui", ".cache/standalone", ".cache/audio/webui",
                ".cache/uploads", "src", "prompts/courses"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    src = CLASSNOTE / "src" / "summarize.py"
    if src.is_file():
        shutil.copy2(str(src), str(root / "src" / "summarize.py"))
    (root / "courses.yaml").write_text(
        "defaults:\n  language: zh\ncourses:\n  - id: demo\n"
        "    data_dir: 演示课\n    name: 演示课\n    category: school\n"
        "    language: zh\n", encoding="utf-8")
    monkeypatch.setattr(jobs_mod, "_model_complete", lambda *a, **k: True)
    monkeypatch.setattr(jobs_mod, "_check_disk_space", lambda *a, **k: None)
    saved = (jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED)
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_ROOT = str(root)
    jobs_mod._STATE_LOADED = False
    try:
        yield root
    finally:
        while True:
            try:
                jobs_mod._QUEUE.get_nowait()
                jobs_mod._QUEUE.task_done()
            except Exception:
                break
        with jobs_mod._LOCK:
            jobs_mod._JOBS.clear()
        jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED = saved


def _state_path(jobs_mod, root):
    return Path(jobs_mod._state_path(str(root)))


def test_persist_serializes_snapshot_and_write(jobs_mod, clean, monkeypatch):
    """可控交错：旧快照不能在新快照之后落盘（修复前最终文件是旧任务）。

    交错设计：
      A 线程先取「旧状态」快照进入写入钩子并等待；主线程随后把内存改成「新状态」
      并 `_persist()`，写完后放行 A。
      · 修复前（锁外写文件）：A 取旧快照后释放锁 → 主线程写新快照 → A 再写旧快照
        → 最终文件是旧任务（丢新任务）→ 本测试失败。
      · 修复后（快照+写入同锁）：A 持锁等待时主线程被挡在锁外；A 超时写出旧快照，
        主线程随后写新快照 → 最终文件是新任务 → 通过。
    """
    root = clean
    state_path = _state_path(jobs_mod, root)
    a_entered = threading.Event()
    b_written = threading.Event()
    real_write = jobs_mod._atomic_write_json
    writes = []

    def wrapped(path, payload):
        ids = [j.get("id") for j in payload["jobs"]]
        writes.append(ids)
        if "job-old" in ids:
            a_entered.set()
            b_written.wait(0.8)          # 给"新快照"插队的机会（旧实现能插进来）
        real_write(path, payload)
        if "job-new" in ids:
            b_written.set()

    monkeypatch.setattr(jobs_mod, "_atomic_write_json", wrapped)

    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-old"] = _rec(jobs_mod, root, "job-old")
    t = threading.Thread(target=jobs_mod._persist, name="persist-old")
    t.start()
    assert a_entered.wait(3), "旧快照没有进入写入阶段"

    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
        jobs_mod._JOBS["job-new"] = _rec(jobs_mod, root, "job-new")
    jobs_mod._persist()                  # 新状态落盘（修复后会被锁挡到 A 写完）
    b_written.set()
    t.join(5)
    assert not t.is_alive(), "旧快照写入线程没结束"

    final = json.loads(state_path.read_text(encoding="utf-8"))
    assert [j["id"] for j in final["jobs"]] == ["job-new"], \
        "旧快照覆盖了新快照（快照与写文件没有串行化）：writes=%r" % (writes,)

    # 重启恢复：读到的是最新任务
    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_LOADED = False
    jobs_mod.init(str(root))
    assert "job-new" in jobs_mod._JOBS and "job-old" not in jobs_mod._JOBS
    assert jobs_mod.status("job-new")["state"] == "done"


def test_concurrent_persist_writers_leave_freshest_state(jobs_mod, clean):
    """多线程「加任务 + 持久化」：最终文件必须包含全部最新任务，重启恢复一致。"""
    root = clean
    n = 8

    def worker(i):
        rec = _rec(jobs_mod, root, "job-%02d" % i)
        with jobs_mod._LOCK:
            jobs_mod._JOBS[rec["id"]] = rec
        jobs_mod._persist()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert all(not t.is_alive() for t in threads)

    final = json.loads(_state_path(jobs_mod, root).read_text(encoding="utf-8"))
    ids = {j["id"] for j in final["jobs"]}
    assert ids == {"job-%02d" % i for i in range(n)}, \
        "最终状态文件漏了并发写入的任务：%r" % sorted(ids)

    with jobs_mod._LOCK:
        jobs_mod._JOBS.clear()
    jobs_mod._STATE_LOADED = False
    jobs_mod.init(str(root))
    assert set(jobs_mod._JOBS) == ids, "重启恢复的任务集与状态文件不一致"


def test_persist_inside_lock_is_reentrant_and_writes(jobs_mod, clean):
    """`_finish` 等可能正持 `_LOCK` 调用 `_persist`：RLock 不能自锁，且要写出文件。"""
    root = clean
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-lock"] = _rec(jobs_mod, root, "job-lock")
        jobs_mod._persist()              # 若这里死锁，测试会超时
    data = json.loads(_state_path(jobs_mod, root).read_text(encoding="utf-8"))
    assert [j["id"] for j in data["jobs"]] == ["job-lock"]


def test_persist_failure_keeps_old_state_and_releases_lock(jobs_mod, clean,
                                                            monkeypatch):
    """写状态文件失败（如 Windows 占用）：不抛异常、不破坏旧文件、锁正常释放。"""
    root = clean
    state_path = _state_path(jobs_mod, root)
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-a"] = _rec(jobs_mod, root, "job-a")
    jobs_mod._persist()
    first = state_path.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise PermissionError(13, "模拟文件被占用", "jobs-state.json")

    with monkeypatch.context() as scoped:
        scoped.setattr(jobs_mod, "_atomic_write_json", boom)
        with jobs_mod._LOCK:
            jobs_mod._JOBS["job-b"] = _rec(jobs_mod, root, "job-b")
        jobs_mod._persist()              # 不应抛出
        # 锁必须已释放（否则整个队列都卡死）。
        # ★ 必须用**另一个线程**试：同线程 RLock 可重入，acquire 必然成功，测不出泄漏。
        got = []

        def probe():
            ok = jobs_mod._LOCK.acquire(timeout=1.0)
            if ok:
                jobs_mod._LOCK.release()
            got.append(ok)

        th = threading.Thread(target=probe, name="lock-probe")
        th.start()
        th.join(2)
        assert got == [True], "持久化失败后 _LOCK 没有释放"

    assert state_path.read_text(encoding="utf-8") == first, "失败不能破坏旧状态文件"
    log = root / "logs" / "webui-state.log"
    assert log.is_file() and "持久化失败" in log.read_text(encoding="utf-8")

    # 恢复后可以继续写入
    jobs_mod._persist()
    data = json.loads(state_path.read_text(encoding="utf-8"))
    assert {j["id"] for j in data["jobs"]} == {"job-a", "job-b"}


def test_persist_real_replace_failure_keeps_old_file_and_cleans_tmp(jobs_mod, clean,
                                                                   monkeypatch):
    """真实的 os.replace 失败（不是替换整个函数）：不留 `.jobs-*.tmp`、旧文件完整、可重试。"""
    root = clean
    state_path = _state_path(jobs_mod, root)
    with jobs_mod._LOCK:
        jobs_mod._JOBS["job-a"] = _rec(jobs_mod, root, "job-a")
    jobs_mod._persist()
    first = state_path.read_text(encoding="utf-8")
    real_replace = jobs_mod.os.replace
    key = os.path.normcase(os.path.abspath(str(state_path)))

    def deny(src, dst, *a, **k):
        if os.path.normcase(os.path.abspath(str(dst))) == key:
            raise PermissionError(13, "模拟文件被占用", str(dst))
        return real_replace(src, dst, *a, **k)

    with monkeypatch.context() as scoped:
        scoped.setattr(jobs_mod.os, "replace", deny)
        with jobs_mod._LOCK:
            jobs_mod._JOBS["job-b"] = _rec(jobs_mod, root, "job-b")
        jobs_mod._persist()                  # 不应抛出

    assert state_path.read_text(encoding="utf-8") == first, "失败不能破坏旧状态文件"
    leftovers = [p.name for p in state_path.parent.glob(".jobs-*.tmp")]
    assert leftovers == [], "失败后临时文件要清掉：%r" % leftovers
    assert (root / "logs" / "webui-state.log").is_file()

    jobs_mod._persist()
    data = json.loads(state_path.read_text(encoding="utf-8"))
    assert {j["id"] for j in data["jobs"]} == {"job-a", "job-b"}


def test_queue_full_submit_standalone_leaves_no_ghost(jobs_mod, clean, monkeypatch):
    """排队满被拒：记录在入表后可能已被别的线程写进状态文件，回滚后必须纠正（不留 ghost）。"""
    root = clean
    src = root / ".cache" / "uploads" / "a.m4a"
    src.write_bytes(b"\x00" * 128)
    real_append = jobs_mod._append_log
    hooks = {"persisted": False}

    def hooked(log_abs, msg):
        if not hooks["persisted"]:
            hooks["persisted"] = True
            jobs_mod._persist()             # 模拟：记录已入表、尚未入队时被别的线程落盘
        return real_append(log_abs, msg)

    monkeypatch.setattr(jobs_mod, "_append_log", hooked)

    def full(item):
        raise queue.Full()

    monkeypatch.setattr(jobs_mod._QUEUE, "put_nowait", full)

    with pytest.raises(jobs_mod.JobQueueFull):
        jobs_mod.submit_standalone(str(root), str(src))

    assert hooks["persisted"], "测试没有造出『记录已落盘』的中间态"
    assert jobs_mod._JOBS == {}, "内存里不能留被拒任务"
    data = json.loads(_state_path(jobs_mod, root).read_text(encoding="utf-8"))
    assert data["jobs"] == [], "状态文件里不能留被拒任务的 ghost：%r" % \
        [j.get("id") for j in data["jobs"]]
    # 重启恢复也不会看到它
    jobs_mod._STATE_LOADED = False
    jobs_mod.init(str(root))
    assert jobs_mod._JOBS == {}


def test_queue_full_submit_leaves_no_ghost(jobs_mod, clean, monkeypatch):
    """课程任务同理：JobQueueFull 回滚后状态文件不能残留被拒任务。"""
    root = clean
    audio = root / "audio" / "演示课" / "第一讲.m4a"
    audio.write_bytes(b"\x00" * 128)
    real_append = jobs_mod._append_log
    hooks = {"persisted": False}

    def hooked(log_abs, msg):
        if not hooks["persisted"]:
            hooks["persisted"] = True
            jobs_mod._persist()
        return real_append(log_abs, msg)

    monkeypatch.setattr(jobs_mod, "_append_log", hooked)

    def full(item):
        raise queue.Full()

    monkeypatch.setattr(jobs_mod._QUEUE, "put_nowait", full)

    with pytest.raises(jobs_mod.JobQueueFull):
        jobs_mod.submit(str(root), str(audio), "demo")

    assert hooks["persisted"], "测试没有造出『记录已落盘』的中间态"
    assert jobs_mod._JOBS == {}
    data = json.loads(_state_path(jobs_mod, root).read_text(encoding="utf-8"))
    assert data["jobs"] == [], "状态文件里不能留被拒任务的 ghost：%r" % \
        [j.get("id") for j in data["jobs"]]


def test_queue_full_rejection_does_not_prune_old_history(jobs_mod, clean, monkeypatch):
    """被拒提交不能顺带剪掉最旧历史：`_prune_locked` 应在入队成功之后才执行。"""
    root = clean
    monkeypatch.setattr(jobs_mod, "MAX_JOBS", 2)
    for jid in ("old-0", "old-1"):
        with jobs_mod._LOCK:
            jobs_mod._JOBS[jid] = _rec(jobs_mod, root, jid)
    jobs_mod._persist()
    before = json.loads(_state_path(jobs_mod, root).read_text(encoding="utf-8"))
    assert {j["id"] for j in before["jobs"]} == {"old-0", "old-1"}

    real_append = jobs_mod._append_log
    hooks = {"persisted": False}

    def hooked(log_abs, msg):
        if not hooks["persisted"]:
            hooks["persisted"] = True
            jobs_mod._persist()
        return real_append(log_abs, msg)

    def full(item):
        raise queue.Full()

    monkeypatch.setattr(jobs_mod, "_append_log", hooked)
    monkeypatch.setattr(jobs_mod._QUEUE, "put_nowait", full)
    src = root / ".cache" / "uploads" / "b.m4a"
    src.write_bytes(b"\x00" * 128)

    with pytest.raises(jobs_mod.JobQueueFull):
        jobs_mod.submit_standalone(str(root), str(src))

    after = json.loads(_state_path(jobs_mod, root).read_text(encoding="utf-8"))
    assert {j["id"] for j in after["jobs"]} == {"old-0", "old-1"}, \
        "被拒提交把旧历史剪掉了：%r" % [j["id"] for j in after["jobs"]]
    assert set(jobs_mod._JOBS) == {"old-0", "old-1"}


# ===========================================================================
# 审查复核补充（2026-12-22 第二波）
# ===========================================================================

def test_cloud_placeholder_is_not_treated_as_link(project, server, monkeypatch):
    """OneDrive / Cloud Files 占位符（带 0x400 属性 + CLOUD tag）不是链接，不能误拒。

    回归：只按 `st_file_attributes & 0x400` 判重解析点会把 OneDrive 里的整个
    data/ 误判成链接 → 课程/笔记全部消失。只认 name-surrogate 位。
    """
    cloud_file = types.SimpleNamespace(st_mode=stat.S_IFREG, st_reparse_tag=0x9000001A,
                                       st_file_attributes=0x400)
    cloud_dir = types.SimpleNamespace(st_mode=stat.S_IFDIR, st_reparse_tag=0x9000001A,
                                      st_file_attributes=0x410)
    junction = types.SimpleNamespace(st_mode=stat.S_IFDIR, st_reparse_tag=0xA0000003,
                                     st_file_attributes=0x410)
    symlink = types.SimpleNamespace(st_mode=stat.S_IFLNK, st_reparse_tag=0xA000000C,
                                    st_file_attributes=0x410)
    real_lstat = os.lstat

    def fake_lstat(path):
        p = str(path)
        if p.endswith(".md"):
            return cloud_file
        if os.path.basename(p) in ("data", "安全教育", "notes", "军事理论"):
            return cloud_dir
        return real_lstat(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(server.os, "lstat", fake_lstat)
        assert server._is_reparse_point("x/第一讲_笔记.md") is False
        assert server._is_reparse_point("x/notes") is False
        # 读取/列表在"云占位符"下仍然正常
        assert server.read_note(str(project), COURSE, "第一讲_笔记.md")["title"] == "第一讲"
        listed = {c["name"]: c for c in server.list_courses(str(project))}
        assert [n["file"] for n in listed[COURSE]["notes"]] == \
            ["第一讲_笔记.md", "第二讲_笔记.md"]

    # 真正的链接 / Junction 仍要被识别
    with monkeypatch.context() as scoped:
        scoped.setattr(server.os, "lstat", lambda p: junction)
        assert server._is_reparse_point("x/notes") is True
    with monkeypatch.context() as scoped:
        scoped.setattr(server.os, "lstat", lambda p: symlink)
        assert server._is_reparse_point("x/file.md") is True


def test_jobs_cloud_placeholder_not_link(jobs_mod, monkeypatch):
    """jobs.py 的同名实现同样只认 name-surrogate（OneDrive 下任务目录不被误判成链接）。"""
    cloud = types.SimpleNamespace(st_mode=stat.S_IFDIR, st_reparse_tag=0x9000001A,
                                  st_file_attributes=0x410)
    junction = types.SimpleNamespace(st_mode=stat.S_IFDIR, st_reparse_tag=0xA0000003,
                                     st_file_attributes=0x410)
    symlink = types.SimpleNamespace(st_mode=stat.S_IFLNK, st_reparse_tag=0xA000000C,
                                    st_file_attributes=0x410)
    with monkeypatch.context() as scoped:
        scoped.setattr(jobs_mod.os, "lstat", lambda p: cloud)
        assert jobs_mod._is_reparse_point("x") is False
    with monkeypatch.context() as scoped:
        scoped.setattr(jobs_mod.os, "lstat", lambda p: junction)
        assert jobs_mod._is_reparse_point("x") is True
    with monkeypatch.context() as scoped:
        scoped.setattr(jobs_mod.os, "lstat", lambda p: symlink)
        assert jobs_mod._is_reparse_point("x") is True


def test_trash_and_restore_reject_in_root_junction(tmp_path, server):
    """回收站/恢复与笔记读写同口径：项目内的 junction 也不能跟过去操作别的课程。"""
    root = tmp_path / "tproj"
    for c in ("甲课", "乙课"):
        (root / "data" / c / "notes").mkdir(parents=True)
    (root / "data" / "乙课" / "notes" / "乙_笔记.md").write_text(_note_text("乙笔记"), encoding="utf-8")
    (root / "data" / "甲课" / "notes" / "甲_笔记.md").write_text(_note_text("甲笔记"), encoding="utf-8")

    item = server.trash_note(str(root), "甲课", "甲_笔记.md")
    item_id = item["id"]
    notes_dir = root / "data" / "甲课" / "notes"
    os.rmdir(notes_dir)                      # 已搬空：让位给 junction
    link = notes_dir
    try:
        if not _make_junction(link, root / "data" / "乙课" / "notes"):
            pytest.skip("本环境不能创建 NTFS Junction")
        with pytest.raises(ValueError):
            server.trash_note(str(root), "甲课", "乙_笔记.md")
        assert (root / "data" / "乙课" / "notes" / "乙_笔记.md").is_file(), \
            "乙课笔记被通过 junction 移入回收站了"
        with pytest.raises(ValueError):
            server.restore_trash_note(str(root), item_id)
        assert not (root / "data" / "甲课" / "notes" / "甲_笔记.md").exists()
        assert not (root / "data" / "乙课" / "notes" / "甲_笔记.md").exists(), \
            "恢复时把文件写到了 junction 目标（乙课）里"
        assert [t["id"] for t in server.list_trash(str(root))] == [item_id], \
            "恢复被拒后回收站项目必须保留"
        assert (root / "data" / "乙课" / "notes" / "乙_笔记.md").is_file()
    finally:
        _remove_junction(link)


def test_trash_storage_dir_junction_is_rejected(tmp_path, server):
    """回收站存储路径（.cache/trash/notes）被换成 Junction：移入/列出都必须拒绝，不往目标写。"""
    root = tmp_path / "tproj2"
    for c in ("甲课", "乙课"):
        (root / "data" / c / "notes").mkdir(parents=True)
    (root / "data" / "甲课" / "notes" / "甲_笔记.md").write_text(_note_text("甲笔记"), encoding="utf-8")
    (root / "data" / "乙课" / "notes" / "乙_笔记.md").write_text(_note_text("乙笔记"), encoding="utf-8")
    storage = root / ".cache" / "trash" / "notes"
    target = root / "data" / "乙课" / "notes"
    try:
        if not _make_junction(storage, target):
            pytest.skip("本环境不能创建 NTFS Junction")
        with pytest.raises(ValueError):
            server.trash_note(str(root), "甲课", "甲_笔记.md")
        assert (root / "data" / "甲课" / "notes" / "甲_笔记.md").is_file(), "源笔记不能丢"
        assert sorted(p.name for p in target.iterdir()) == ["乙_笔记.md"], \
            "不能往 junction 目标（乙课 notes）里写回收站项目"
        assert server.list_trash(str(root)) == []
    finally:
        _remove_junction(storage)


def test_long_and_dotdot_names_are_not_listed_or_break_reorder(project, server):
    """异常文件名（>240 / 含 `..`）不再列出，也不会让整门课无法排序。"""
    notes_dir = project / "data" / COURSE / "notes"
    long_name = ("长" * 236) + "_笔记.md"     # 242 字符，超过 240 上限
    assert len(long_name) > 240
    try:
        (notes_dir / long_name).write_text(_note_text("超长"), encoding="utf-8")
    except OSError:
        pytest.skip("本机未启用 LongPathsEnabled / 无法创建 242 字符文件名")
    (notes_dir / "a..b.md").write_text(_note_text("点点"), encoding="utf-8")

    listed = [n["file"] for n in
              {c["name"]: c for c in server.list_courses(str(project))}[COURSE]["notes"]]
    assert listed == ["第一讲_笔记.md", "第二讲_笔记.md"], "不可读的异常文件名不该列出"

    # 用列出的文件名排序：成功（旧实现会被超长名整单拒绝）
    order = server.reorder_notes(str(project), COURSE, [listed[1], listed[0]])
    assert order == [listed[1], listed[0]]
    assert server.read_note(str(project), COURSE, listed[1])["title"] == "第二讲"
    after = [n["file"] for n in
             {c["name"]: c for c in server.list_courses(str(project))}[COURSE]["notes"]]
    assert after == [listed[1], listed[0]], "排序结果应反映在列表顺序里"
    # 直接读/改异常名仍按非法拒绝
    with pytest.raises(ValueError):
        server.read_note(str(project), COURSE, long_name)
    with pytest.raises(ValueError):
        server.read_note(str(project), COURSE, "a..b.md")
