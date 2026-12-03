# -*- coding: utf-8 -*-
"""输出文件的安全性测试（DATA-04）。

三件事
------
1. **防静默覆盖**：笔记是给人看的最终产物，很可能被手工整理过。
   直接覆盖等于把那些修改抹掉且毫无提示 —— 所以默认不覆盖，要 `--force`。
2. **原子写**：整理要调几分钟的付费 API；写盘时崩溃/断电不能留下
   "看起来完整但内容截断"的笔记（下游只检查文件存在，比报错更危险）。
3. **截断状态**：`finish_reason == "length"` 说明撞到 max_tokens，
   笔记是残缺的。必须能从日志里读出来，并让任务带上 partial 标记。

测试约束：不调用真实 API（`call_api` 全 mock）、不读真实 `.env`。
"""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


# ---------------------------------------------------------------------------
# 公共夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def summarize_mod():
    import importlib
    import summarize
    return importlib.reload(summarize)


@pytest.fixture
def fake_project(tmp_path, monkeypatch, summarize_mod):
    root = tmp_path / "proj"
    (root / "transcripts" / "demo").mkdir(parents=True)
    tr = root / "transcripts" / "demo" / "lecture.txt"
    tr.write_text("老师：今天讲三个问题。\n" * 40, encoding="utf-8")
    (root / "courses.yaml").write_text(
        "defaults:\n  language: zh\ncourses:\n  - id: demo\n"
        "    data_dir: 演示课\n    name: 演示课\n    category: school\n",
        encoding="utf-8")
    monkeypatch.setattr(summarize_mod, "find_project_root", lambda: str(root))
    for var in ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL"):
        monkeypatch.delenv(var, raising=False)
    return {"root": root, "transcript": tr}


def run(summarize_mod, monkeypatch, project, out, extra=None, content="# 笔记\n"):
    """跑一次 main()，mock 掉 API 调用。返回 (退出码, 捕获的 finish_reason)。"""
    state = {"finish_reason": "stop"}

    def fake_call_api(api_key, model, system, user, max_tokens, temperature,
                      **kwargs):
        return {
            "choices": [{"message": {"content": content},
                         "finish_reason": state["finish_reason"]}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    monkeypatch.setattr(summarize_mod, "call_api", fake_call_api)
    argv = [str(project["transcript"]), "--course", "demo",
            "--api-key", "fake-key-for-tests", "--out", str(out)]
    argv += list(extra or [])
    monkeypatch.setattr(sys, "argv", ["summarize.py"] + argv)
    code = summarize_mod.main()
    return code, state


# ---------------------------------------------------------------------------
# 1. 防静默覆盖
# ---------------------------------------------------------------------------

def test_existing_note_is_not_overwritten_by_default(
        summarize_mod, monkeypatch, fake_project, tmp_path):
    out = tmp_path / "note.md"
    out.write_text("我自己手工整理的笔记，别删我！", encoding="utf-8")

    code, _ = run(summarize_mod, monkeypatch, fake_project, out)

    assert code == 6, "已存在且没给 --force 时应拒绝覆盖（返回码 6）"
    assert out.read_text(encoding="utf-8") == "我自己手工整理的笔记，别删我！"


def test_force_allows_overwrite(summarize_mod, monkeypatch, fake_project, tmp_path):
    out = tmp_path / "note.md"
    out.write_text("旧内容", encoding="utf-8")

    code, _ = run(summarize_mod, monkeypatch, fake_project, out, ["--force"])

    assert code == 0
    assert "笔记" in out.read_text(encoding="utf-8")
    assert "旧内容" not in out.read_text(encoding="utf-8")


def test_new_note_needs_no_force(summarize_mod, monkeypatch, fake_project, tmp_path):
    out = tmp_path / "note.md"
    code, _ = run(summarize_mod, monkeypatch, fake_project, out)
    assert code == 0
    assert out.is_file()


# ---------------------------------------------------------------------------
# 2. 原子写
# ---------------------------------------------------------------------------

def test_note_write_is_atomic(summarize_mod, monkeypatch, fake_project, tmp_path):
    """写盘过程中出错 → 目标文件保持原样（或不存在），且不留临时垃圾。"""
    out = tmp_path / "note.md"

    def boom(*a, **k):
        raise OSError("模拟磁盘写满")

    monkeypatch.setattr(summarize_mod, "atomic_write_text", boom)

    with pytest.raises(OSError):
        run(summarize_mod, monkeypatch, fake_project, out)

    assert not out.exists(), "失败时不该出现半截笔记"
    leftovers = [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]
    assert leftovers == [], "临时文件应当被清理：%r" % leftovers


def test_atomic_write_replaces_content(summarize_mod, tmp_path):
    target = tmp_path / "x.md"
    target.write_text("OLD", encoding="utf-8")
    summarize_mod.atomic_write_text(str(target), "NEW")
    assert target.read_text(encoding="utf-8") == "NEW"


def test_atomic_write_creates_parent_dirs(summarize_mod, tmp_path):
    target = tmp_path / "a" / "b" / "c.md"
    summarize_mod.atomic_write_text(str(target), "hi")
    assert target.read_text(encoding="utf-8") == "hi"


# ---------------------------------------------------------------------------
# 3. 截断检测
# ---------------------------------------------------------------------------

def test_short_answer_has_no_truncated_flag(
        summarize_mod, monkeypatch, fake_project, tmp_path):
    out = tmp_path / "note.md"
    code, _ = run(summarize_mod, monkeypatch, fake_project, out)
    assert code == 0
    text = out.read_text(encoding="utf-8")
    assert "截断" not in text
    assert "FINISH_REASON" not in text


def test_finish_reason_length_marks_note_truncated(
        summarize_mod, monkeypatch, fake_project, tmp_path, capsys):
    out = tmp_path / "note.md"

    def fake_call_api(api_key, model, system, user, max_tokens, temperature,
                      **kwargs):
        return {
            "choices": [{"message": {"content": "# 残缺笔记\n"},
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 32768},
        }

    monkeypatch.setattr(summarize_mod, "call_api", fake_call_api)
    monkeypatch.setattr(sys, "argv", [
        "summarize.py", str(fake_project["transcript"]), "--course", "demo",
        "--api-key", "fake-key-for-tests", "--out", str(out)])

    assert summarize_mod.main() == 0, "截断也应算成功（笔记本身有效）"

    text = out.read_text(encoding="utf-8")
    assert "截断: true" in text, "frontmatter 必须标出截断：\n" + text[:400]

    captured = capsys.readouterr()
    assert "FINISH_REASON=length" in (captured.out + captured.err), \
        "缺少机器可读标记，jobs.py 无法判定 partial"


def test_finish_reason_missing_is_treated_as_complete(
        summarize_mod, monkeypatch, fake_project, tmp_path):
    """老接口可能不返回 finish_reason —— 拿不到结论时按完整处理，不要误报。"""
    out = tmp_path / "note.md"

    def fake_call_api(*a, **k):
        return {"choices": [{"message": {"content": "# 笔记\n"}}], "usage": {}}

    monkeypatch.setattr(summarize_mod, "call_api", fake_call_api)
    monkeypatch.setattr(sys, "argv", [
        "summarize.py", str(fake_project["transcript"]), "--course", "demo",
        "--api-key", "fake-key-for-tests", "--out", str(out)])

    assert summarize_mod.main() == 0
    assert "截断" not in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 4. 调用方必须带 --force（否则重跑会被自己拦下来）
# ---------------------------------------------------------------------------

def test_jobs_passes_force_to_summarize():
    src = (ROOT.parent / "classnote-webui" / "jobs.py")
    if not src.is_file():
        pytest.skip("找不到 jobs.py（本项目布局已变）")
    text = src.read_text(encoding="utf-8")
    assert '"--force"' in text, "jobs.py 重跑任务时必须显式要求覆盖"


def test_watch_inbox_passes_force_to_summarize():
    text = (ROOT / "src" / "watch_inbox.py").read_text(encoding="utf-8")
    assert '"--force"' in text, "watch_inbox.py 调 summarize 时也必须带 --force"


def test_jobs_reads_finish_reason_marker():
    src = ROOT.parent / "classnote-webui" / "jobs.py"
    if not src.is_file():
        pytest.skip("找不到 jobs.py（本项目布局已变）")
    text = src.read_text(encoding="utf-8")
    assert "FINISH_REASON=length" in text
    assert '"partial"' in text, "status() 必须公开 partial 字段"
