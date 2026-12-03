# -*- coding: utf-8 -*-
"""任务状态里的 `partial` 字段（DATA-04）。

背景
----
`summarize.py` 在 `finish_reason == "length"` 时会打印固定标记
`FINISH_REASON=length`。`jobs.py` 读日志文件把它转成 `record["_partial"]`，
再通过 `status()` 公开成 `partial`，前端据此显示"（部分）"。

为什么要这么绕：summarize 是**独立子进程**，没法直接改父进程内存，
只能通过日志传结论。这里测的正是这条链路的每一环。
"""
import time

import pytest


@pytest.fixture
def jobs_mod():
    import jobs
    return jobs


# ---------------------------------------------------------------------------
# _log_has_marker：跨进程传状态的载体
# ---------------------------------------------------------------------------

def test_marker_found(jobs_mod, tmp_path):
    log = tmp_path / "run.log"
    log.write_text("普通输出\nFINISH_REASON=length\n后面还有\n", encoding="utf-8")
    assert jobs_mod._log_has_marker(str(log), "FINISH_REASON=length") is True


def test_marker_absent(jobs_mod, tmp_path):
    log = tmp_path / "run.log"
    log.write_text("一切正常\n结束原因: stop\n", encoding="utf-8")
    assert jobs_mod._log_has_marker(str(log), "FINISH_REASON=length") is False


def test_marker_missing_file_is_not_an_error(jobs_mod, tmp_path):
    """日志不存在时应返回 False，而不是把整个任务搞崩。"""
    assert jobs_mod._log_has_marker(str(tmp_path / "nope.log"),
                                    "FINISH_REASON=length") is False


# ---------------------------------------------------------------------------
# _snapshot：公开字段
# ---------------------------------------------------------------------------

def _minimal_record(**over):
    record = {
        "id": "job-test",
        "state": jobs_mod.STATE_QUEUED if hasattr(jobs_mod, "STATE_QUEUED") else "queued",
        "step": "",
        "stepIndex": 0,
        "message": "",
        "audio": "a.m4a",
        "courseId": "demo",
        "courseName": "演示课",
        "logFile": "logs/x.log",
        "outputs": {},
        "error": "",
        "startedAt": "",
        "endedAt": "",
        "_logAbs": "",
        "_created": time.time(),
        "_ended": None,
        "_language": "zh",
        "_volumeDb": None,
        "_duration": "",
        "_sampleRate": "",
        "_normalized": False,
        "_partial": False,
    }
    record.update(over)
    return record


def test_snapshot_defaults_partial_false(jobs_mod):
    snap = jobs_mod._snapshot(_minimal_record())
    assert snap["partial"] is False


def test_snapshot_exposes_partial_true(jobs_mod):
    snap = jobs_mod._snapshot(_minimal_record(_partial=True))
    assert snap["partial"] is True


def test_snapshot_tolerates_missing_partial_key(jobs_mod):
    """老记录里没有 _partial 时不能崩（状态可能来自旧代码）。"""
    record = _minimal_record()
    del record["_partial"]
    snap = jobs_mod._snapshot(record)
    assert snap["partial"] is False
