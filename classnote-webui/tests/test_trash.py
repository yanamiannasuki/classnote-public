# -*- coding: utf-8 -*-
"""课程笔记回收站的行为测试（移入 / 来源关联 / 恢复 / 永久删除 / 到期清理）。

对应《功能实施记录.md》模块 2「课程笔记回收站」的六条要求：

1. 移入回收站只把 Markdown 移到 `.cache/trash/notes/<ID>/`，原音频、转写稿原位原样；
   frontmatter 没有「来源」字段时不关联任何文件，永久删除也不误删同名文件；
2. 有「来源」时精确匹配本课程 `transcripts/<课>/` 下的 TXT/SRT/JSON；
   `audio/<课>/` 只有在恰好一份同名音频时才建立关联；
3. 恢复把 Markdown 放回原课程目录；目标位置已有同名文件时报错、不覆盖；
   恢复后的笔记不再受 30 天清理期限约束；
4. 永久删除的保守性：只删「登记时记录过且 size/mtime 未变」的文件；
   被改过、被其它有效笔记 / 其它回收站项目引用、路径越界的文件一律保留；
5. 30 天到期清理：过期项目被清理、未过期的保留、清理可重入（连续跑不报错不误删）；
6. 移走课程最后一篇笔记后，课程仍留在课程列表里。

所有测试都在 `tmp_path` 里搭一个假项目根（`data/`、`transcripts/`、`audio/`），
不读写任何真实课程数据，也不启动 HTTP 服务、不访问网络、不调用付费 API。
"""
import datetime
import json
import os
import re
import shutil

import pytest

COURSE = "高等数学"


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _write(path, text="x"):
    """写一个 UTF-8 文本文件（自动建父目录），返回 Path。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _snapshot(path):
    """(字节, size, mtime_ns) —— 用来断言"移入回收站没有碰来源文件"。"""
    st = os.stat(path)
    return path.read_bytes(), st.st_size, st.st_mtime_ns


def _item_dir(project, item_id):
    """回收站项目目录：.cache/trash/notes/<32 位 ID>/。"""
    return project / ".cache" / "trash" / "notes" / item_id


def _read_item(project, item_id):
    return json.loads((_item_dir(project, item_id) / "item.json").read_text(encoding="utf-8"))


def _write_item(project, item_id, item):
    _write(_item_dir(project, item_id) / "item.json",
           json.dumps(item, ensure_ascii=False))


def _set_expires(project, item_id, delta):
    """篡改回收站项目的到期时间（测试 30 天清理用，不 sleep 赌时序）。"""
    item = _read_item(project, item_id)
    item["expiresAt"] = (datetime.datetime.now() + delta).isoformat(timespec="seconds")
    _write_item(project, item_id, item)


def _linked_paths(item):
    return {entry["path"] for entry in item["linkedFiles"]}


def make_note(project, filename, *, source=None, sources=None, course=COURSE):
    """在 `data/<course>/notes/` 下写一篇最小笔记。

    * `source="第1讲.txt"` → 单来源，写成 `来源: 第1讲.txt`（管道单段录音的格式）；
    * `sources=["第1讲.txt", "第2讲.txt"]` → 多来源，写成 `来源:` + 缩进列表
      （`summarize.build_frontmatter` 合并多段录音时的格式）；
    * 两者都不给 → 完全没有「来源」字段。
    """
    lines = ["---", "课程: " + course]
    if sources is not None:
        lines.append("来源:")
        lines.extend("  - " + s for s in sources)
    elif source is not None:
        lines.append("来源: " + source)
    lines += ["---", "", "# " + filename[:-3], "", "正文内容。", ""]
    return _write(project / "data" / course / "notes" / filename, "\n".join(lines))


def expected_links():
    """「第1讲」完整关联集合：三份转写稿（txt/srt/json）+ 唯一同名音频。"""
    return {
        "transcripts/%s/第1讲.txt" % COURSE,
        "transcripts/%s/第1讲.srt" % COURSE,
        "transcripts/%s/第1讲.json" % COURSE,
        "audio/%s/第1讲.m4a" % COURSE,
    }


# ---------------------------------------------------------------------------
# 夹具：假项目根 + 一套「第1讲」源文件
# ---------------------------------------------------------------------------

@pytest.fixture
def project(tmp_path):
    """假的项目根：只建 data/、transcripts/、audio/ 三个目录。"""
    root = tmp_path / "proj"
    for sub in ("data", "transcripts", "audio"):
        (root / sub).mkdir(parents=True)
    return root


@pytest.fixture
def sources(project):
    """一套「第1讲」的源文件：txt/srt/json 三份转写稿 + 唯一同名音频 + 干扰用第2讲。"""
    transcript_dir = project / "transcripts" / COURSE
    audio_dir = project / "audio" / COURSE
    return {
        "txt": _write(transcript_dir / "第1讲.txt"),
        "srt": _write(transcript_dir / "第1讲.srt"),
        "json": _write(transcript_dir / "第1讲.json"),
        "other": _write(transcript_dir / "第2讲.txt"),
        "audio": _write(audio_dir / "第1讲.m4a"),
    }


# ---------------------------------------------------------------------------
# 1. 移入回收站：只动 Markdown
# ---------------------------------------------------------------------------

def test_trash_moves_only_markdown_and_keeps_sources(project, sources, server):
    """移入回收站只动 Markdown：笔记进 .cache/trash/notes/<ID>/，音频/转写稿原位原样。"""
    note = make_note(project, "第1讲.md", source="第1讲.txt")
    note_bytes = note.read_bytes()
    before = {name: _snapshot(path) for name, path in sources.items()}

    result = server.trash_note(str(project), COURSE, "第1讲.md")

    assert result["filename"] == "第1讲.md"
    assert result["linkedCount"] == 4
    assert re.fullmatch(r"[0-9a-f]{32}", result["id"]), "回收站项目编号应为 32 位十六进制"
    assert not note.exists(), "Markdown 应被移出课程笔记目录"

    folder = _item_dir(project, result["id"])
    assert sorted(p.name for p in folder.iterdir()) == ["item.json", "第1讲.md"], \
        "回收站目录里只该有 item.json 和笔记本身（不能留下 .item.tmp）"
    assert (folder / "第1讲.md").read_bytes() == note_bytes, "回收站里的笔记字节应与原文件一致"

    for name, path in sources.items():
        assert path.exists(), "来源文件不能被移走：%s" % name
        assert _snapshot(path) == before[name], "来源文件不能被改动：%s" % name

    item = _read_item(project, result["id"])
    assert item["course"] == COURSE
    assert item["filename"] == "第1讲.md"
    assert _linked_paths(item) == expected_links()
    for entry in item["linkedFiles"]:
        # 登记时记录的 size/mtime 必须与文件现状一致（永久删除时就靠它判断"没变过"）
        stat = os.stat(project / entry["path"])
        assert entry["size"] == stat.st_size
        assert entry["mtimeNs"] == stat.st_mtime_ns


def test_list_trash_reports_30_day_window(project, server):
    """回收站项目保留 30 天：expiresAt = deletedAt + 30 天，列表里显示剩余 30 天。"""
    make_note(project, "第1讲.md")
    result = server.trash_note(str(project), COURSE, "第1讲.md")

    items = server.list_trash(str(project))
    assert len(items) == 1
    item = items[0]
    assert item["id"] == result["id"]
    assert item["daysLeft"] == server.TRASH_RETENTION_DAYS == 30

    deleted = datetime.datetime.fromisoformat(item["deletedAt"])
    expires = datetime.datetime.fromisoformat(item["expiresAt"])
    assert expires - deleted == datetime.timedelta(days=30)


# ---------------------------------------------------------------------------
# 2. 「来源」精确匹配本课程的转写稿 / 唯一同名音频
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("source", [
    "第1讲.txt",                 # 管道默认写法（只写 basename）
    "transcripts/第1讲.txt",     # 带相对目录也能认
    "资料/第1讲.txt",            # 任意目录前缀都只取文件名
])
def test_source_matches_only_its_own_course_files(project, sources, server, source):
    """「来源」只按文件名精确匹配本课程 transcripts/<课>/ 与 audio/<课>/ 下的文件。"""
    make_note(project, "第1讲.md", source=source)

    result = server.trash_note(str(project), COURSE, "第1讲.md")
    item = _read_item(project, result["id"])

    assert result["linkedCount"] == 4
    assert _linked_paths(item) == expected_links()
    assert "transcripts/%s/第2讲.txt" % COURSE not in _linked_paths(item), \
        "来源没提到的第2讲不能被关联"


def test_source_does_not_match_other_course(project, server):
    """其它课程目录下的同名转写稿不能被误关联（只认本课程的 data_dir）。"""
    _write(project / "transcripts" / "线性代数" / "第1讲.txt")
    _write(project / "transcripts" / COURSE / "第1讲.txt")
    make_note(project, "第1讲.md", source="第1讲.txt")

    result = server.trash_note(str(project), COURSE, "第1讲.md")
    item = _read_item(project, result["id"])

    assert _linked_paths(item) == {"transcripts/%s/第1讲.txt" % COURSE}


def test_audio_linked_only_when_single_name_match(project, sources, server):
    """audio/ 下有两份同 stem 音频（如 .m4a + .mp3）时不关联，避免误删其中一份。"""
    _write(project / "audio" / COURSE / "第1讲.mp3")   # 制造同名冲突
    make_note(project, "第1讲.md", source="第1讲.txt")

    result = server.trash_note(str(project), COURSE, "第1讲.md")
    item = _read_item(project, result["id"])

    assert result["linkedCount"] == 3
    assert _linked_paths(item) == {
        "transcripts/%s/第1讲.txt" % COURSE,
        "transcripts/%s/第1讲.srt" % COURSE,
        "transcripts/%s/第1讲.json" % COURSE,
    }, "两份同名音频时 audio 目录不应建立关联"


def test_missing_source_field_links_nothing_and_deletes_nothing(project, server):
    """没有「来源」字段：不关联任何文件；永久删除时也不碰同名的转写稿/音频。"""
    transcript = _write(project / "transcripts" / COURSE / "第1讲.txt")
    audio = _write(project / "audio" / COURSE / "第1讲.m4a")
    note = make_note(project, "第1讲.md")               # 故意不写「来源」

    result = server.trash_note(str(project), COURSE, "第1讲.md")
    item = _read_item(project, result["id"])
    assert result["linkedCount"] == 0
    assert item["linkedFiles"] == []

    out = server.permanently_delete_trash_note(str(project), result["id"])
    assert out["deleted"] is True
    assert out["removedFiles"] == []
    assert out["preservedFiles"] == []
    assert transcript.exists(), "没有登记过的转写稿绝不能删"
    assert audio.exists(), "没有登记过的音频绝不能删"
    assert not note.exists()
    assert not _item_dir(project, result["id"]).exists()


def test_multiple_sources_are_all_linked(project, server):
    """多段录音合并成的笔记（「来源」是列表）应分别关联每一讲的转写稿。

    ★ 这是「来源匹配」要求的一部分：build_frontmatter 在 sources 多于一条时
      写的是 `来源:` + 缩进列表（summarize.py:639-646），webui 侧必须能解析它，
      否则多段录音的笔记永远不会关联任何源文件（server.py:220-223、844-849；
      永久删除时只能保守地全部保留）。

    回归：这里曾经是 xfail —— read_frontmatter 先用 `meta[k] = ""` 记下空的
      「来源:」，后续列表项因 setdefault 不覆盖已有键而全部丢弃。
      修复见 test_bugfix_regressions.py::test_frontmatter_parses_block_list_sources。
    """
    _write(project / "transcripts" / COURSE / "第1讲.txt")
    _write(project / "transcripts" / COURSE / "第2讲.txt")
    make_note(project, "合并笔记.md", sources=["第1讲.txt", "第2讲.txt"])

    result = server.trash_note(str(project), COURSE, "合并笔记.md")
    item = _read_item(project, result["id"])

    assert _linked_paths(item) == {
        "transcripts/%s/第1讲.txt" % COURSE,
        "transcripts/%s/第2讲.txt" % COURSE,
    }


# ---------------------------------------------------------------------------
# 3. 恢复
# ---------------------------------------------------------------------------

def test_restore_puts_note_back_to_original_course(project, sources, server):
    """恢复：Markdown 回到 data/<课>/notes/，内容一致；回收站记录消失；源文件不受影响。"""
    note = make_note(project, "第1讲.md", source="第1讲.txt")
    original = note.read_bytes()
    result = server.trash_note(str(project), COURSE, "第1讲.md")

    out = server.restore_trash_note(str(project), result["id"])

    assert out == {"restored": True, "course": COURSE, "filename": "第1讲.md"}
    assert note.is_file()
    assert note.read_bytes() == original
    assert not _item_dir(project, result["id"]).exists()
    assert server.list_trash(str(project)) == []
    for path in sources.values():
        assert path.exists(), "恢复笔记不能动音频/转写稿"


def test_restore_collision_raises_and_never_overwrites(project, server):
    """恢复撞名：按实现抛 FileExistsError（不覆盖），两边内容都保住；移走同名文件后可恢复。"""
    note = make_note(project, "第1讲.md")
    trashed_bytes = note.read_bytes()
    result = server.trash_note(str(project), COURSE, "第1讲.md")

    later_bytes = b"later note at the same path\n"
    note.write_bytes(later_bytes)                      # 原位置后来又有同名笔记

    with pytest.raises(FileExistsError, match="已存在同名笔记"):
        server.restore_trash_note(str(project), result["id"])

    assert note.read_bytes() == later_bytes, "撞名时不能覆盖原位置的文件"
    assert (_item_dir(project, result["id"]) / "第1讲.md").read_bytes() == trashed_bytes, \
        "撞名被拒绝时不能丢掉回收站里的原笔记"
    assert [it["id"] for it in server.list_trash(str(project))] == [result["id"]], \
        "撞名失败后回收站项目应原样保留"

    note.unlink()                                      # 移走撞名文件后重试
    server.restore_trash_note(str(project), result["id"])
    assert note.read_bytes() == trashed_bytes


def test_restore_cancels_cleanup_deadline(project, server):
    """恢复后不再受 30 天期限约束：旧记录即使已过期，cleanup 也不会删恢复出来的笔记。"""
    note = make_note(project, "第1讲.md")
    result = server.trash_note(str(project), COURSE, "第1讲.md")
    _set_expires(project, result["id"], datetime.timedelta(days=-1))   # 假装已过期

    server.restore_trash_note(str(project), result["id"])
    assert note.is_file()

    server.cleanup_trash(str(project))
    assert note.is_file(), "恢复后的笔记被当成过期项目误删了"
    assert server.list_trash(str(project)) == []


def test_restore_recreates_missing_course_directory(project, server):
    """恢复到原课程目录：data/<课>/ 被删掉时，恢复会重建目录并放回笔记。"""
    note = make_note(project, "第1讲.md")
    content = note.read_bytes()
    result = server.trash_note(str(project), COURSE, "第1讲.md")

    shutil.rmtree(project / "data" / COURSE)
    assert not (project / "data" / COURSE).exists()

    server.restore_trash_note(str(project), result["id"])
    assert note.parent.is_dir()
    assert note.read_bytes() == content


# ---------------------------------------------------------------------------
# 4. 永久删除的保守性
# ---------------------------------------------------------------------------

def test_permanent_delete_removes_unchanged_linked_files(project, sources, server):
    """永久删除：笔记和「登记后没变过」的关联文件一起删，回收站目录清空。"""
    note = make_note(project, "第1讲.md", source="第1讲.txt")
    result = server.trash_note(str(project), COURSE, "第1讲.md")
    linked = _linked_paths(_read_item(project, result["id"]))
    assert linked == expected_links()

    out = server.permanently_delete_trash_note(str(project), result["id"])

    assert out["deleted"] is True
    assert set(out["removedFiles"]) == linked
    assert out["preservedFiles"] == []
    assert not note.exists()
    assert not _item_dir(project, result["id"]).exists()
    for rel in linked:
        assert not (project / rel).exists(), "未变化的登记文件应被删除：%s" % rel


def test_permanent_delete_keeps_modified_source(project, sources, server):
    """永久删除的保守性：转写稿内容被改过（size 变了）→ 保留，只删没变的音频。"""
    make_note(project, "第1讲.md", source="第1讲.txt")
    result = server.trash_note(str(project), COURSE, "第1讲.md")

    changed = project / "transcripts" / COURSE / "第1讲.txt"
    changed_bytes = b"manually edited transcript, much longer than before\n"
    changed.write_bytes(changed_bytes)

    out = server.permanently_delete_trash_note(str(project), result["id"])

    assert set(out["preservedFiles"]) == {"transcripts/%s/第1讲.txt" % COURSE}
    assert set(out["removedFiles"]) == expected_links() - {"transcripts/%s/第1讲.txt" % COURSE}
    assert changed.read_bytes() == changed_bytes, "改过的文件必须原样保留"
    assert not (project / "audio" / COURSE / "第1讲.m4a").exists()


def test_permanent_delete_keeps_source_with_changed_mtime(project, sources, server):
    """永久删除的保守性：内容没变、但 mtime 被改过 → 同样保留。"""
    make_note(project, "第1讲.md", source="第1讲.txt")
    result = server.trash_note(str(project), COURSE, "第1讲.md")
    item = _read_item(project, result["id"])
    entry = next(x for x in item["linkedFiles"] if x["path"].endswith("第1讲.txt"))
    path = project / entry["path"]

    stat = path.stat()
    assert stat.st_size == entry["size"]                # 只改 mtime，内容字节不变
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert path.stat().st_mtime_ns != entry["mtimeNs"]

    out = server.permanently_delete_trash_note(str(project), result["id"])

    assert set(out["preservedFiles"]) == {entry["path"]}
    assert path.exists(), "mtime 变过的文件必须保留"


def test_permanent_delete_keeps_files_referenced_by_active_note(project, sources, server):
    """被仍在 data/ 里的有效笔记引用的源文件 → 保留；引用消失后才允许删。"""
    make_note(project, "复习笔记.md", source="第1讲.txt")     # 另一篇有效笔记
    make_note(project, "第1讲.md", source="第1讲.txt")
    result = server.trash_note(str(project), COURSE, "第1讲.md")

    out = server.permanently_delete_trash_note(str(project), result["id"])

    assert out["removedFiles"] == []
    assert set(out["preservedFiles"]) == expected_links()
    for rel in expected_links():
        assert (project / rel).exists(), "仍被有效笔记引用的文件不能删：%s" % rel

    # 把最后一篇引用它的笔记也移入回收站并删除，引用消失后文件才真正删除
    second = server.trash_note(str(project), COURSE, "复习笔记.md")
    out2 = server.permanently_delete_trash_note(str(project), second["id"])
    assert set(out2["removedFiles"]) == expected_links()
    for rel in expected_links():
        assert not (project / rel).exists()


def test_permanent_delete_keeps_files_referenced_by_other_trash_item(project, sources, server):
    """被其它回收站项目引用的源文件 → 保留；最后一个引用被删时才真正删除。"""
    make_note(project, "第1讲.md", source="第1讲.txt")
    make_note(project, "第二篇.md", source="第1讲.txt")
    first = server.trash_note(str(project), COURSE, "第1讲.md")
    second = server.trash_note(str(project), COURSE, "第二篇.md")

    out = server.permanently_delete_trash_note(str(project), first["id"])

    assert out["removedFiles"] == []
    assert set(out["preservedFiles"]) == expected_links()
    for rel in expected_links():
        assert (project / rel).exists(), "仍被其它回收站项目引用的文件不能删：%s" % rel
    assert [it["id"] for it in server.list_trash(str(project))] == [second["id"]]

    out2 = server.permanently_delete_trash_note(str(project), second["id"])
    assert set(out2["removedFiles"]) == expected_links()
    for rel in expected_links():
        assert not (project / rel).exists()


def test_permanent_delete_rejects_paths_outside_course_source_dirs(project, tmp_path, server):
    """永久删除只认本课程 audio/、transcripts/ 下的登记路径；`..` 逃逸/指向项目外 → 保留。"""
    outside = _write(tmp_path / "outside.mp3", "项目外的文件，不属于任何课程")
    other_course_audio = _write(project / "audio" / "线性代数" / "第1讲.m4a")
    other_course_transcript = _write(project / "transcripts" / "线性代数" / "第1讲.txt")
    data_note = make_note(project, "其它笔记.md")        # data/ 下的普通文件，不属可删范围
    make_note(project, "第1讲.md")
    result = server.trash_note(str(project), COURSE, "第1讲.md")
    item = _read_item(project, result["id"])

    def entry(rel, real):
        """造一条"stat 完全匹配、只有路径非法"的登记记录，把防线逼到路径校验上。"""
        stat = os.stat(real)
        return {"path": rel, "size": stat.st_size, "mtimeNs": stat.st_mtime_ns}

    malicious = [
        entry("../outside.mp3", outside),
        entry("audio/%s/../../outside.mp3" % COURSE, outside),
        entry("audio/线性代数/第1讲.m4a", other_course_audio),
        entry("transcripts/线性代数/第1讲.txt", other_course_transcript),
        entry("data/%s/notes/其它笔记.md" % COURSE, data_note),
        entry("C:/Windows/evil.mp3", outside),
        entry("audio\\%s\\第1讲.m4a" % COURSE, other_course_audio),
    ]
    item["linkedFiles"] = malicious
    _write_item(project, result["id"], item)

    out = server.permanently_delete_trash_note(str(project), result["id"])

    assert out["removedFiles"] == []
    assert set(out["preservedFiles"]) == {x["path"] for x in malicious}
    assert outside.read_bytes() == "项目外的文件，不属于任何课程".encode("utf-8")
    assert other_course_audio.exists() and other_course_transcript.exists()
    assert data_note.exists()
    # 笔记本身和回收站记录仍然照常删除，只是越界的"关联文件"不能被删
    assert not (project / "data" / COURSE / "notes" / "第1讲.md").exists()
    assert not _item_dir(project, result["id"]).exists()


def test_permanent_delete_refuses_tampered_course(project, server):
    """回收站记录里的课程名被改成 `..`：永久删除直接拒绝，笔记和记录都还在。"""
    note = make_note(project, "第1讲.md")
    result = server.trash_note(str(project), COURSE, "第1讲.md")
    item = _read_item(project, result["id"])
    item["course"] = ".."
    _write_item(project, result["id"], item)

    with pytest.raises(ValueError, match="数据目录名"):
        server.permanently_delete_trash_note(str(project), result["id"])

    assert (_item_dir(project, result["id"]) / "第1讲.md").is_file(), \
        "拒绝删除时不能把回收站里的笔记删掉"
    assert _read_item(project, result["id"])["course"] == ".."


# ---------------------------------------------------------------------------
# 5. 30 天到期清理
# ---------------------------------------------------------------------------

def test_cleanup_removes_only_expired_items(project, server):
    """30 天清理：过期项目连同没变过的关联文件一起清掉；未过期项目原样保留。"""
    transcript = _write(project / "transcripts" / COURSE / "第1讲.txt")
    make_note(project, "第1讲.md", source="第1讲.txt")
    make_note(project, "第2讲.md")
    expired = server.trash_note(str(project), COURSE, "第1讲.md")
    alive = server.trash_note(str(project), COURSE, "第2讲.md")
    _set_expires(project, expired["id"], datetime.timedelta(days=-1))
    _set_expires(project, alive["id"], datetime.timedelta(days=30))

    server.cleanup_trash(str(project))

    assert not _item_dir(project, expired["id"]).exists()
    assert not transcript.exists(), "过期项目里未变化的关联文件应被清理"
    assert [it["id"] for it in server.list_trash(str(project))] == [alive["id"]]
    assert (_item_dir(project, alive["id"]) / "第2讲.md").is_file()


def test_cleanup_is_reentrant(project, server):
    """清理可重入：连续跑不会报错，也不会误删未过期项目 / 未变化的文件。"""
    tr1 = _write(project / "transcripts" / COURSE / "第1讲.txt")
    tr2 = _write(project / "transcripts" / COURSE / "第2讲.txt")
    make_note(project, "第1讲.md", source="第1讲.txt")
    make_note(project, "第2讲.md", source="第2讲.txt")
    expired = server.trash_note(str(project), COURSE, "第1讲.md")
    alive = server.trash_note(str(project), COURSE, "第2讲.md")
    _set_expires(project, expired["id"], datetime.timedelta(days=-1))
    _set_expires(project, alive["id"], datetime.timedelta(days=10))

    server.cleanup_trash(str(project))                 # 第一次：清掉过期项目
    folder = _item_dir(project, alive["id"])
    files_before = sorted(p.name for p in folder.iterdir())
    server.cleanup_trash(str(project))                 # 第二次
    server.cleanup_trash(str(project))                 # 再来一次也应当无害

    assert sorted(p.name for p in folder.iterdir()) == files_before
    assert tr2.exists(), "未过期项目的关联文件不能被误删"
    assert [it["id"] for it in server.list_trash(str(project))] == [alive["id"]]
    assert not _item_dir(project, expired["id"]).exists()
    assert not tr1.exists()


def test_cleanup_keeps_modified_source_of_expired_item(project, server):
    """到期清理沿用同样的保守策略：关联文件被改过 → 只清笔记和记录，留下文件。"""
    transcript = _write(project / "transcripts" / COURSE / "第1讲.txt")
    make_note(project, "第1讲.md", source="第1讲.txt")
    result = server.trash_note(str(project), COURSE, "第1讲.md")

    changed = b"changed after trashing; must survive cleanup\n"
    transcript.write_bytes(changed)
    _set_expires(project, result["id"], datetime.timedelta(days=-1))

    server.cleanup_trash(str(project))

    assert not _item_dir(project, result["id"]).exists()
    assert transcript.read_bytes() == changed, "改过的关联文件不能被到期清理删掉"


# ---------------------------------------------------------------------------
# 6. 删掉课程最后一篇笔记后课程仍在列表
# ---------------------------------------------------------------------------

def test_course_stays_listed_after_last_note_trashed(project, server):
    """移走课程最后一篇笔记后，课程仍留在课程列表（notes 为空），源文件也还在。"""
    transcript = _write(project / "transcripts" / COURSE / "第1讲.txt")
    audio = _write(project / "audio" / COURSE / "第1讲.m4a")
    make_note(project, "唯一笔记.md", source="第1讲.txt")

    before = server.list_courses(str(project))
    assert [(c["name"], len(c["notes"])) for c in before] == [(COURSE, 1)]

    server.trash_note(str(project), COURSE, "唯一笔记.md")

    after = server.list_courses(str(project))
    assert [c["name"] for c in after] == [COURSE], "删掉最后一篇笔记后课程不能从列表消失"
    assert after[0]["notes"] == []
    assert transcript.exists() and audio.exists()


# ---------------------------------------------------------------------------
# 附：移入回收站的入参校验（拒绝时不产生回收站项目、不动笔记）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("course,filename", [
    ("..", "第1讲.md"),
    ("CON", "第1讲.md"),
    (COURSE, "../第1讲.md"),
    (COURSE, "第1讲.txt"),
])
def test_trash_rejects_invalid_course_or_filename(project, server, course, filename):
    """非法课程名/文件名被拒绝：不产生回收站项目，也不动已有笔记。"""
    note = make_note(project, "第1讲.md")

    with pytest.raises(ValueError, match="数据目录名|笔记文件名"):
        server.trash_note(str(project), course, filename)

    assert server.list_trash(str(project)) == []
    assert note.is_file(), "被拒绝的请求不能动笔记"
