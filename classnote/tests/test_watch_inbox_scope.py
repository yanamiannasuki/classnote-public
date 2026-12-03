# -*- coding: utf-8 -*-
"""`watch_inbox.scan_once()` 的 keep_inbox 作用域回归测试（BUG-02）。

缺陷
----
`scan_once()` 内部写了 `if ok and not args.keep_inbox:`，
但 `args` 是 `main()` 的**局部变量**，`scan_once` 里根本看不见。
后果：
* `--once` 模式：转录和笔记都生成完之后，在归档那一步抛 NameError 崩掉；
* 持续监听模式：异常被外层 `except Exception` 吞掉，原录音**永远不归档**，
  inbox/ 里越堆越多，而且没有任何提示。

这里的测试在修复前会以 `TypeError`（不认 keep_inbox 关键字）失败，
修复后应全部通过 —— 是一个真正的红灯转绿灯回归测试。

测试约束：不转写、不调 API、不读写项目里的真实 inbox / 状态文件 / 日志。
"""
import pytest

import watch_inbox as wi


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """把 scan_once 的外部依赖全部替换掉，只保留它自己的控制流。"""
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    # 一个"够大"的假录音（scan_once 会跳过 < 100KB 的文件）
    audio = inbox / "演示课_20260101.m4a"
    audio.write_bytes(b"\0" * (wi.MIN_AUDIO_BYTES + 4096))

    course = {"id": "demo", "name": "演示课", "data_dir": "demo"}

    archived = []
    monkeypatch.setattr(wi, "INBOX", str(inbox))
    monkeypatch.setattr(wi, "PROJECT", str(tmp_path))
    monkeypatch.setattr(wi, "log", lambda *a, **k: None)
    monkeypatch.setattr(wi, "save_state", lambda state: None)
    monkeypatch.setattr(wi, "detect_course", lambda path, courses, root: (course, "测试"))
    monkeypatch.setattr(wi, "decide_and_process",
                        lambda *a, **k: (True, "完成"))
    monkeypatch.setattr(wi, "archive_audio",
                        lambda src, ddir: archived.append((src, ddir)) or str(tmp_path / "moved.m4a"))
    # 跳过"等文件大小稳定"的 3 秒 sleep
    monkeypatch.setattr(wi.time, "sleep", lambda s: None)

    return {"course": course, "archived": archived, "audio": audio}


def test_scan_once_accepts_keep_inbox_keyword(wired):
    """修复前：TypeError（函数不认识 keep_inbox 参数）。"""
    state = {}
    n = wi.scan_once(state, [wired["course"]], None, {}, False, [],
                     keep_inbox=False)
    assert n == 1


def test_scan_once_archives_when_keep_inbox_is_false(wired):
    """默认行为：处理成功后把原录音归档。"""
    state = {}
    wi.scan_once(state, [wired["course"]], None, {}, False, [],
                 keep_inbox=False)

    assert len(wired["archived"]) == 1, "keep_inbox=False 时应当归档一次"
    src, ddir = wired["archived"][0]
    assert ddir == "demo"


def test_scan_once_keeps_source_when_keep_inbox_is_true(wired):
    """--keep-inbox：不归档，原文件留在 inbox 里。"""
    state = {}
    wi.scan_once(state, [wired["course"]], None, {}, False, [],
                 keep_inbox=True)

    assert wired["archived"] == [], "keep_inbox=True 时不应归档"


def test_scan_once_default_is_to_archive(wired):
    """不传 keep_inbox 时应保持旧行为（默认归档），保证向后兼容。"""
    state = {}
    wi.scan_once(state, [wired["course"]], None, {}, False, [])

    assert len(wired["archived"]) == 1


def test_scan_once_does_not_archive_on_failure(wired, monkeypatch):
    """处理失败时不归档（失败的文件要留在原处等人工处理）。"""
    monkeypatch.setattr(wi, "decide_and_process", lambda *a, **k: (False, "失败"))

    state = {}
    wi.scan_once(state, [wired["course"]], None, {}, False, [],
                 keep_inbox=False)

    assert wired["archived"] == []
    assert state, "失败也应记录状态，避免下次无脑重跑"


def test_scan_once_dry_run_does_not_persist_state(wired, monkeypatch):
    """dry-run 只报告不执行：不归档源文件，也不落盘状态。

    注意：内存里的 state 仍会被标记为 running —— 这是有意的，
    让下一次扫描看到"上次没跑完"从而再报告一次。真正的契约是**不写文件**，
    否则一次预演会被当成"已完成"，真跑时被直接跳过（项目里实际踩过这个坑）。
    """
    saved = []
    monkeypatch.setattr(wi, "save_state", lambda state: saved.append(dict(state)))

    state = {}
    wi.scan_once(state, [wired["course"]], None, {}, True, [],
                 keep_inbox=False)

    assert wired["archived"] == [], "dry-run 不应归档源文件"
    assert saved == [], "dry-run 不应把状态写进磁盘"
