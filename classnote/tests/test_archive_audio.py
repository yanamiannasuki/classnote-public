# -*- coding: utf-8 -*-
"""归档原始录音的测试（DATA-03）。

要防的事故
----------
`archive_audio()` 旧实现这样判断重复：

```python
if os.path.getsize(dest) == os.path.getsize(src):
    os.remove(src)          # ← 不可逆删除
```

两处错误：

1. **判据不成立**：同名 + 同大小完全可能是两个不同的录音
   （比如同样长度的两段课堂开头）。删错就等于永久丢失源材料。
2. **删除本身不可逆**：收益只是"inbox 里少一个文件"，风险却是丢掉唯一源材料。

现在的规则：内容相同 → 保留 inbox 副本；内容不同 → 换名归档，两份都留下。
测试全程在 tmp_path 里，不碰真实 audio/ 和 inbox/。
"""
import hashlib

import pytest

import watch_inbox as wi


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def project(tmp_path, monkeypatch):
    """临时项目根 + 空的 audio/inbox。"""
    root = tmp_path / "proj"
    (root / "audio").mkdir(parents=True)
    (root / "inbox").mkdir()
    monkeypatch.setattr(wi, "PROJECT", str(root))
    monkeypatch.setattr(wi, "log", lambda *a, **k: None)
    return root


def make_inbox_file(root, name, content):
    p = root / "inbox" / name
    p.write_bytes(content)
    return p


# ---------------------------------------------------------------------------
# 正常归档
# ---------------------------------------------------------------------------

def test_archive_moves_when_no_conflict(project):
    src = make_inbox_file(project, "lecture.m4a", b"CONTENT-A")
    src_digest = digest(src)

    dest = wi.archive_audio(str(src), "演示课")

    assert dest is not None
    assert not src.exists(), "归档后 inbox 里不该还有它"
    assert (project / "audio" / "演示课" / "lecture.m4a").is_file()
    assert digest(project / "audio" / "演示课" / "lecture.m4a") == src_digest


# ---------------------------------------------------------------------------
# 关键：同名同大小但内容不同，绝不能被删
# ---------------------------------------------------------------------------

def test_same_name_same_size_different_content_keeps_both(project):
    """DATA-03 的核心回归：同名同大小 ≠ 同一个文件。"""
    old = b"AAAAAAAAAA"                      # 10 字节
    new = b"BBBBBBBBBB"                      # 也是 10 字节，内容不同
    assert len(old) == len(new)

    archived = project / "audio" / "演示课" / "lecture.m4a"
    archived.parent.mkdir(parents=True)
    archived.write_bytes(old)

    src = make_inbox_file(project, "lecture.m4a", new)
    dest = wi.archive_audio(str(src), "演示课")

    assert not src.exists(), "应当被归档（移动走）"
    assert archived.read_bytes() == old, "旧文件被覆盖了！"
    assert dest != str(archived), "应当换一个名字"
    assert open(dest, "rb").read() == new
    # 两份都在
    files = sorted(p.name for p in (project / "audio" / "演示课").iterdir())
    assert len(files) == 2, "两份录音都应保留：%r" % files


def test_same_name_different_size_keeps_both(project):
    archived = project / "audio" / "演示课" / "lecture.m4a"
    archived.parent.mkdir(parents=True)
    archived.write_bytes(b"OLD")

    src = make_inbox_file(project, "lecture.m4a", b"NEW-CONTENT-LONGER")
    dest = wi.archive_audio(str(src), "演示课")

    assert archived.read_bytes() == b"OLD"
    assert open(dest, "rb").read() == b"NEW-CONTENT-LONGER"


# ---------------------------------------------------------------------------
# 真正重复：内容一致 —— 也不能删
# ---------------------------------------------------------------------------

def test_identical_content_is_not_deleted(project):
    """内容一致说明确实重复，但**不做不可逆删除**：inbox 副本保留。"""
    content = b"IDENTICAL-CONTENT"
    archived = project / "audio" / "演示课" / "lecture.m4a"
    archived.parent.mkdir(parents=True)
    archived.write_bytes(content)

    src = make_inbox_file(project, "lecture.m4a", content)
    dest = wi.archive_audio(str(src), "演示课")

    assert dest == str(archived)
    assert src.is_file(), "内容相同的副本也应保留在 inbox（不删）"
    assert src.read_bytes() == content
    assert archived.read_bytes() == content


def test_identical_content_is_byte_identical(project):
    """上面那条的加强版：确认比较的是内容而不是大小/时间。"""
    content = bytes(range(256)) * 4
    archived = project / "audio" / "演示课" / "x.m4a"
    archived.parent.mkdir(parents=True)
    archived.write_bytes(content)

    src = make_inbox_file(project, "x.m4a", content)
    wi.archive_audio(str(src), "演示课")

    assert src.is_file()
    assert digest(src) == digest(archived)


# ---------------------------------------------------------------------------
# 边界
# ---------------------------------------------------------------------------

def test_multiple_conflicts_get_distinct_names(project):
    """连续三次同名不同内容：三个不同名字，一个都不能覆盖。"""
    d = project / "audio" / "演示课"
    d.mkdir(parents=True)
    (d / "a.m4a").write_bytes(b"FIRST")

    names = []
    for i, content in enumerate([b"SECOND", b"THIRD", b"FOURTH"], 1):
        src = make_inbox_file(project, "a.m4a", content)
        dest = wi.archive_audio(str(src), "演示课")
        names.append(dest)

    assert len(set(names)) == 3, "归档名必须互不相同：%r" % names
    assert len(list(d.iterdir())) == 4, "原有 1 个 + 新的 3 个"


def test_failure_returns_none_and_keeps_source(project, monkeypatch):
    """归档失败（比如没有写权限）时，源文件必须留在 inbox。"""
    src = make_inbox_file(project, "lecture.m4a", b"X")

    def boom(*a, **k):
        raise OSError("模拟：目标目录不可写")

    monkeypatch.setattr(wi.shutil, "move", boom)

    assert wi.archive_audio(str(src), "演示课") is None
    assert src.is_file(), "归档失败时不能丢源文件"


def test_digest_helper_handles_missing_file(tmp_path):
    assert wi.file_digest(str(tmp_path / "不存在")) is None
