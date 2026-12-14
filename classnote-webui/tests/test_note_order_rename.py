# -*- coding: utf-8 -*-
"""笔记显示顺序、标题编辑、隐藏目录过滤（2026-12-15 新增）。

功能（用户需求）：
  · 主页面的讲次条 / 笔记顺序可手动调整（拖动讲次，或「前移 / 后移」按钮）；
    顺序存 `data/<课程>/.note-order.json`，默认「讲次 → 类型 → 文件名」作为兜底。
  · 可编辑笔记标题（页面顶部显示的名字 = 正文第一个 H1）；只改这一行，
    不动 frontmatter / 文件名 / 正文其它内容。
  · `data/` 下隐藏目录（如 Obsidian 的 `.obsidian`）不再被当成课程列出来。
"""
import io
import json
import os
import urllib.parse
from pathlib import Path

import pytest

from http_helpers import host_header, json_post_headers, raw_request

COURSE = "演示课"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def project(tmp_path):
    root = tmp_path / "classnote"
    notes = root / "data" / COURSE / "notes"
    notes.mkdir(parents=True)
    return root


def _write(root, filename, text):
    p = Path(root) / "data" / COURSE / "notes" / filename
    p.write_text(text, encoding="utf-8")
    return p


def _note(title, lecture="", kind="课堂笔记", extra=""):
    head = "---\n课程: %s\n" % COURSE
    if lecture:
        head += "讲次: %s\n" % lecture
    head += "类型: %s\n%s---\n\n# %s\n\n正文内容。\n" % (kind, extra, title)
    return head


def _names(root, course=COURSE):
    courses = server_list(root)
    c = [x for x in courses if x["name"] == course][0]
    return [n["file"] for n in c["notes"]]


def server_list(root):
    import server
    return server.list_courses(str(root))


# ---------------------------------------------------------------------------
# 1. 隐藏目录过滤
# ---------------------------------------------------------------------------

def test_hidden_dirs_are_not_listed_as_courses(project, server):
    (project / "data" / ".obsidian").mkdir(parents=True)
    (project / "data" / ".obsidian" / "app.json").write_text("{}", encoding="utf-8")
    _write(project, "第一讲_笔记.md", _note("第一讲", "第一讲"))
    # 一个 0 篇笔记的正常课程（新建课程还没录音）仍应显示
    (project / "data" / "英语").mkdir(parents=True)

    names = [c["name"] for c in server.list_courses(str(project))]
    assert ".obsidian" not in names, "Obsidian 配置目录不该被当成课程"
    assert names == sorted([COURSE, "英语"]), names


def test_hidden_dir_with_notes_is_still_skipped(project, server):
    hidden_notes = project / "data" / ".obsidian" / "notes"
    hidden_notes.mkdir(parents=True)
    (hidden_notes / "x_笔记.md").write_text(_note("隐藏"), encoding="utf-8")
    _write(project, "第一讲_笔记.md", _note("第一讲", "第一讲"))
    names = [c["name"] for c in server.list_courses(str(project))]
    assert names == [COURSE], names


# ---------------------------------------------------------------------------
# 2. 手动顺序：reorder_notes / list_courses
# ---------------------------------------------------------------------------

def test_default_order_is_lecture_kind_filename(project, server):
    _write(project, "b_笔记.md", _note("第二讲", "第二讲"))
    _write(project, "a_笔记.md", _note("第一讲", "第一讲"))
    _write(project, "c_汇报.md", _note("第一组汇报", "第二讲", kind="小组汇报分析"))
    assert _names(project) == ["a_笔记.md", "b_笔记.md", "c_汇报.md"]


def test_reorder_saves_and_list_courses_follows(project, server):
    for i, fn in enumerate(["a_笔记.md", "b_笔记.md", "c_笔记.md"], 1):
        _write(project, fn, _note("第%d讲" % i, "第%d讲" % i))
    order = ["c_笔记.md", "a_笔记.md", "b_笔记.md"]
    saved = server.reorder_notes(str(project), COURSE, order)
    assert saved == order
    assert _names(project) == order
    # 落盘文件在课程目录下、是隐藏文件、可读
    op = project / "data" / COURSE / ".note-order.json"
    assert op.is_file()
    data = json.loads(op.read_text(encoding="utf-8"))
    assert data["order"] == order
    # 重新加载（模拟重启/新进程读取）顺序仍在
    assert _names(project) == order


def test_reorder_partial_appends_missing_in_default_order(project, server):
    for i, fn in enumerate(["a_笔记.md", "b_笔记.md", "c_笔记.md"], 1):
        _write(project, fn, _note("第%d讲" % i, "第%d讲" % i))
    # 只给后两篇 → a 按默认排序追加到末尾
    saved = server.reorder_notes(str(project), COURSE, ["c_笔记.md", "b_笔记.md"])
    assert saved == ["c_笔记.md", "b_笔记.md", "a_笔记.md"]
    assert _names(project) == saved


def test_reorder_new_note_goes_to_end(project, server):
    for i, fn in enumerate(["a_笔记.md", "b_笔记.md"], 1):
        _write(project, fn, _note("第%d讲" % i, "第%d讲" % i))
    server.reorder_notes(str(project), COURSE, ["b_笔记.md", "a_笔记.md"])
    _write(project, "新笔记.md", _note("新讲", "第三讲"))
    assert _names(project) == ["b_笔记.md", "a_笔记.md", "新笔记.md"]


def test_reorder_unknown_file_rejected_without_writing(project, server):
    _write(project, "a_笔记.md", _note("第一讲", "第一讲"))
    with pytest.raises(ValueError, match="笔记不存在"):
        server.reorder_notes(str(project), COURSE, ["a_笔记.md", "不存在.md"])
    assert not (project / "data" / COURSE / ".note-order.json").exists()


@pytest.mark.parametrize("bad", ["../evil.md", "sub/x.md", "x.txt", 123, None, "..\\evil.md"])
def test_reorder_invalid_entries_rejected(project, server, bad):
    _write(project, "a_笔记.md", _note("第一讲", "第一讲"))
    with pytest.raises(ValueError):
        server.reorder_notes(str(project), COURSE, [bad])


def test_reorder_bad_course_and_missing_course(project, server):
    with pytest.raises(ValueError):
        server.reorder_notes(str(project), "../evil", [])
    with pytest.raises(FileNotFoundError):
        server.reorder_notes(str(project), "不存在课程", [])
    with pytest.raises(ValueError):
        server.reorder_notes(str(project), COURSE, "not-a-list")


def test_reorder_dedupes_duplicate_files(project, server):
    for i, fn in enumerate(["a_笔记.md", "b_笔记.md"], 1):
        _write(project, fn, _note("第%d讲" % i, "第%d讲" % i))
    saved = server.reorder_notes(str(project), COURSE,
                                 ["b_笔记.md", "b_笔记.md", "a_笔记.md"])
    assert saved == ["b_笔记.md", "a_笔记.md"]


def test_corrupt_or_stale_order_file_falls_back(project, server):
    for i, fn in enumerate(["a_笔记.md", "b_笔记.md"], 1):
        _write(project, fn, _note("第%d讲" % i, "第%d讲" % i))
    op = project / "data" / COURSE / ".note-order.json"
    op.write_text("{not json", encoding="utf-8")
    assert _names(project) == ["a_笔记.md", "b_笔记.md"]
    # 顺序文件里混入不存在的文件 / 路径穿越条目 → 忽略
    op.write_text(json.dumps({"order": ["../evil.md", "已删除.md", "b_笔记.md", "a_笔记.md"]},
                             ensure_ascii=False), encoding="utf-8")
    assert _names(project) == ["b_笔记.md", "a_笔记.md"]
    # 非 dict / 非 list
    op.write_text(json.dumps(["b_笔记.md"]), encoding="utf-8")
    assert _names(project) == ["a_笔记.md", "b_笔记.md"]


# ---------------------------------------------------------------------------
# 3. 改标题
# ---------------------------------------------------------------------------

def test_rename_replaces_first_h1_only(project, server):
    p = _write(project, "习概_笔记.md",
               "---\n课程: 演示课\n讲次: 第一讲\n来源: 录音.txt\n---\n\n"
               "# 旧标题（导论）\n\n## 一、章节\n\n正文 **加粗**。\n\n# 文末另一个大标题\n")
    before = p.read_text(encoding="utf-8")
    res = server.rename_note_title(str(project), COURSE, "习概_笔记.md", "新标题 · 测试")
    assert res == {"file": "习概_笔记.md", "title": "新标题 · 测试"}
    after = p.read_text(encoding="utf-8")
    assert "# 新标题 · 测试\n" in after
    assert "旧标题" not in after
    assert "## 一、章节" in after and "# 文末另一个大标题" in after, "正文其它内容必须保留"
    assert "来源: 录音.txt" in after and "讲次: 第一讲" in after, "frontmatter 必须保留"
    assert after.replace("# 新标题 · 测试", "# 旧标题（导论）") == before, "只改 H1 那一行"
    # /api/courses 和 read_note 都反映新标题
    assert server.read_note(str(project), COURSE, "习概_笔记.md")["title"] == "新标题 · 测试"
    assert _names(project) == ["习概_笔记.md"]


def test_rename_trims_and_updates_list_title(project, server):
    _write(project, "a_笔记.md", _note("旧名", "第一讲"))
    server.rename_note_title(str(project), COURSE, "a_笔记.md", "  新名字  ")
    notes = server.list_courses(str(project))[0]["notes"]
    assert notes[0]["title"] == "新名字"


def test_rename_adds_h1_when_missing(project, server):
    p = _write(project, "无标题_笔记.md",
               "---\n课程: 演示课\n来源: x.txt\n---\n\n正文第一段。\n")
    server.rename_note_title(str(project), COURSE, "无标题_笔记.md", "补上的标题")
    text = p.read_text(encoding="utf-8")
    assert "# 补上的标题\n\n正文第一段。" in text
    assert "---\n课程: 演示课\n来源: x.txt\n---\n" in text, "frontmatter 原样保留"
    assert server.read_note(str(project), COURSE, "无标题_笔记.md")["title"] == "补上的标题"


def test_rename_without_frontmatter(project, server):
    p = _write(project, "plain_笔记.md", "# 旧标题\n\n正文\n")
    server.rename_note_title(str(project), COURSE, "plain_笔记.md", "新标题")
    assert p.read_text(encoding="utf-8") == "# 新标题\n\n正文\n"


def test_rename_preserves_crlf(project, server):
    p = project / "data" / COURSE / "notes" / "crlf_笔记.md"
    p.write_bytes("---\r\n课程: 演示课\r\n---\r\n\r\n# 旧标题\r\n\r\n正文\r\n".encode("utf-8"))
    server.rename_note_title(str(project), COURSE, "crlf_笔记.md", "新标题")
    data = p.read_bytes()
    assert b"# \xe6\x96\xb0\xe6\xa0\x87\xe9\xa2\x98\r\n" in data
    assert b"\n" in data and data.count(b"\r\n") == 7, "换行风格保持 CRLF"


def test_rename_is_noop_when_title_unchanged(project, server):
    p = _write(project, "a_笔记.md", _note("同名", "第一讲"))
    before = p.read_bytes()
    server.rename_note_title(str(project), COURSE, "a_笔记.md", "同名")
    assert p.read_bytes() == before


@pytest.mark.parametrize("bad", ["", "   ", "a\nb", "a\rb", "a\tb", "x" * 201, None, 123])
def test_rename_rejects_bad_titles(project, server, bad):
    _write(project, "a_笔记.md", _note("旧名", "第一讲"))
    before = (project / "data" / COURSE / "notes" / "a_笔记.md").read_bytes()
    with pytest.raises(ValueError):
        server.rename_note_title(str(project), COURSE, "a_笔记.md", bad)
    assert (project / "data" / COURSE / "notes" / "a_笔记.md").read_bytes() == before


def test_rename_missing_note_and_path_traversal(project, server):
    with pytest.raises(FileNotFoundError):
        server.rename_note_title(str(project), COURSE, "不存在.md", "新标题")
    (project / "outside.md").write_text("# 外部\n", encoding="utf-8")
    with pytest.raises(ValueError):
        server.rename_note_title(str(project), COURSE, "../outside.md", "新标题")
    with pytest.raises(ValueError):
        server.rename_note_title(str(project), COURSE, "a.txt", "新标题")
    assert (project / "outside.md").read_text(encoding="utf-8") == "# 外部\n"


def test_rename_does_not_touch_other_notes(project, server):
    _write(project, "a_笔记.md", _note("甲", "第一讲"))
    _write(project, "b_笔记.md", _note("乙", "第二讲"))
    b_before = (project / "data" / COURSE / "notes" / "b_笔记.md").read_bytes()
    server.rename_note_title(str(project), COURSE, "a_笔记.md", "甲改")
    assert (project / "data" / COURSE / "notes" / "b_笔记.md").read_bytes() == b_before


# ---------------------------------------------------------------------------
# 4. HTTP 接口
# ---------------------------------------------------------------------------

def _post(live, path, payload, token=None):
    headers = json_post_headers(live["port"], token=live["token"] if token is None else token)
    return raw_request(live["port"], "POST", path, headers,
                       json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _get_json(live, path):
    st, body = raw_request(live["port"], "GET", path, host_header(live["port"]))
    return st, json.loads(body.decode("utf-8"))


def _seed_live_notes(live, texts):
    root = Path(live["root"]) / "data" / COURSE / "notes"
    root.mkdir(parents=True, exist_ok=True)
    for fn, t in texts.items():
        (root / fn).write_text(t, encoding="utf-8")


def test_http_reorder_and_courses_order(live):
    _seed_live_notes(live, {
        "a_笔记.md": _note("第一讲", "第一讲"),
        "b_笔记.md": _note("第二讲", "第二讲"),
        "c_笔记.md": _note("第三讲", "第三讲"),
    })
    st, body = _post(live, "/api/notes/reorder",
                     {"course": COURSE, "files": ["c_笔记.md", "a_笔记.md", "b_笔记.md"]})
    assert st == 200, body
    d = json.loads(body.decode("utf-8"))
    assert d["ok"] is True and d["order"] == ["c_笔记.md", "a_笔记.md", "b_笔记.md"]
    st, courses = _get_json(live, "/api/courses")
    assert st == 200
    c = [x for x in courses["courses"] if x["name"] == COURSE][0]
    assert [n["file"] for n in c["notes"]] == ["c_笔记.md", "a_笔记.md", "b_笔记.md"]


def test_http_reorder_requires_token(live):
    _seed_live_notes(live, {"a_笔记.md": _note("第一讲", "第一讲")})
    headers = json_post_headers(live["port"])       # 无 token
    st, _ = raw_request(live["port"], "POST", "/api/notes/reorder", headers,
                        json.dumps({"course": COURSE, "files": ["a_笔记.md"]}).encode())
    assert st == 403
    assert not (Path(live["root"]) / "data" / COURSE / ".note-order.json").exists()


def test_http_reorder_unknown_file_400(live):
    _seed_live_notes(live, {"a_笔记.md": _note("第一讲", "第一讲")})
    st, body = _post(live, "/api/notes/reorder",
                     {"course": COURSE, "files": ["nope.md"]})
    assert st == 400
    assert "笔记不存在" in json.loads(body.decode("utf-8"))["error"]


def test_http_rename_and_courses_title(live):
    _seed_live_notes(live, {"a_笔记.md": _note("旧名", "第一讲")})
    st, body = _post(live, "/api/notes/rename",
                     {"course": COURSE, "file": "a_笔记.md", "title": "我的新标题"})
    assert st == 200, body
    assert json.loads(body.decode("utf-8")) == {"file": "a_笔记.md", "title": "我的新标题"}
    st, courses = _get_json(live, "/api/courses")
    c = [x for x in courses["courses"] if x["name"] == COURSE][0]
    assert c["notes"][0]["title"] == "我的新标题"
    st, note = _get_json(live, "/api/note?course=%s&file=%s"
                         % (urllib.parse.quote(COURSE), urllib.parse.quote("a_笔记.md")))
    assert st == 200 and note["title"] == "我的新标题"
    assert note["body"].strip() == "正文内容。"
    # 文件本身：新 H1 在、frontmatter / 来源未动
    text = (Path(live["root"]) / "data" / COURSE / "notes" / "a_笔记.md").read_text(encoding="utf-8")
    assert "# 我的新标题" in text and "课程: 演示课" in text


def test_http_rename_errors(live):
    _seed_live_notes(live, {"a_笔记.md": _note("旧名", "第一讲")})
    st, body = _post(live, "/api/notes/rename",
                     {"course": COURSE, "file": "a_笔记.md", "title": "   "})
    assert st == 400
    st, body = _post(live, "/api/notes/rename",
                     {"course": COURSE, "file": "不存在.md", "title": "x"})
    assert st == 404
    st, body = _post(live, "/api/notes/rename",
                     {"course": COURSE, "file": "a_笔记.md", "title": 123})
    assert st == 400
    st, body = _post(live, "/api/notes/rename",
                     {"course": "../evil", "file": "a_笔记.md", "title": "x"})
    assert st == 400


def test_http_rename_requires_token(live):
    _seed_live_notes(live, {"a_笔记.md": _note("旧名", "第一讲")})
    headers = json_post_headers(live["port"])
    st, _ = raw_request(live["port"], "POST", "/api/notes/rename", headers,
                        json.dumps({"course": COURSE, "file": "a_笔记.md", "title": "x"}).encode())
    assert st == 403
    assert "# 旧名" in (Path(live["root"]) / "data" / COURSE / "notes" / "a_笔记.md").read_text(encoding="utf-8")


def test_http_courses_hides_obsidian(live):
    (Path(live["root"]) / "data" / ".obsidian").mkdir(parents=True)
    _seed_live_notes(live, {"a_笔记.md": _note("第一讲", "第一讲")})
    st, courses = _get_json(live, "/api/courses")
    assert st == 200
    names = [c["name"] for c in courses["courses"]]
    assert ".obsidian" not in names and COURSE in names


# ---------------------------------------------------------------------------
# 5. 前端结构/标记
# ---------------------------------------------------------------------------

def test_frontend_reorder_and_rename_markers():
    html = (Path(__file__).resolve().parent.parent / "index.html").read_text(encoding="utf-8")
    # 笔记头部的按钮
    for needle in ['id="noteMoveUp"', 'id="noteMoveDown"', 'id="renameNoteBtn"',
                   'id="docTitle"', "← 前移", "后移 →", "改标题", "移入回收站"]:
        assert needle in html, "缺 %s" % needle
    # 排序逻辑：拖动 + 按钮 + 保存 + 同步禁用态
    for needle in ["function reorderNotes(", "function moveNoteBy(", "function syncMoveButtons(",
                   "async function reorderNotes", "railDragEndedAt", "dragNoteFile",
                   "drop-before", "drop-after", "/api/notes/reorder",
                   "if(Date.now() - railDragEndedAt < 300) return;"]:
        assert needle in html, "缺 %s" % needle
    # 标题编辑
    for needle in ["function startRenameNote(", "async function saveNoteTitle(",
                   "/api/notes/rename", "noteTitleInput", "noteTitleSave", "noteTitleCancel"]:
        assert needle in html, "缺 %s" % needle
    # 旧服务（未重启）时给重启提示
    assert "需要重启 classnote 服务后生效" in html
    # 拖动相关 CSS
    assert ".tick.dragging{opacity:.35;}" in html
    assert ".tick.drop-before::before" in html and ".tick.drop-after::after" in html
