# -*- coding: utf-8 -*-
"""
课程注册表（courses.yaml）的测试。

★ 设计原则：**测试不硬编码用户的课程**
------------------------------------------------------------------
课程注册表是**每个用户自己的课表**，属于个人配置。如果测试里写死
"必须是某几门具体的课"，那测试就只在作者机器上成立，
换个人用就全红 —— 这对开源项目是致命的。

所以本文件分两类测试：

  1. **契约测试**（`test_registry_*`）
     只校验 courses.yaml 的**结构与规则**（字段齐不齐、分类合不合法、
     id 有没有重复），完全不关心具体是哪几门课。
     用户怎么改课表都能通过。

  2. **逻辑测试**（`test_parse_*` / `test_find_*`）
     用 `sample_courses` 夹具里的**虚构课程**测解析与匹配逻辑。
     数据在内存里造，与磁盘配置无关。

没有 courses.yaml 时，契约测试会自动 skip（首次 clone 的正常状态）。
"""
import pytest


# =====================================================================
# 一、契约测试：只校验结构，不关心具体课程
# =====================================================================
def test_registry_parses(courses, course_defaults):
    """courses.yaml 能被解析，且至少注册了一门课。"""
    assert len(courses) >= 1, "课程列表是空的 —— 至少需要注册一门课"

    for c in courses:
        assert isinstance(c, dict), f"课程项应是字典，实际 {type(c).__name__}"

    # defaults 必须解析出关键项
    for key in ("whisper_model", "compute_type", "device",
                "language", "summary_model"):
        assert key in course_defaults, f"defaults 缺少 {key}"


def test_registry_ids_are_unique(courses):
    """课程 id 不能重复（重复会导致 find_course 行为不确定）。"""
    ids = [c.get("id") for c in courses if c.get("id")]
    dup = {i for i in ids if ids.count(i) > 1}
    assert not dup, f"存在重复的课程 id: {dup}"


@pytest.mark.parametrize("field", ["id", "name", "prompt"])
def test_registry_has_required_field(courses, field):
    """每门课都必须具备 id / name / prompt。

    参数化后，缺哪个字段会**逐字段独立报告**，
    而不是"第一个缺字段的课让整个测试崩掉"。
    """
    missing = [c.get("id", "<无id>") for c in courses if field not in c]
    assert not missing, f"以下课程缺少 {field}: {missing}"


def test_registry_category_is_valid(courses):
    """category 只能是 school / outside（或省略）。

    这条保护"分类不被打乱" —— 例如加校外课时拼错成 "outisde"，
    它会悄悄落进未知分类。
    """
    allowed = {"school", "outside", None}
    bad = [(c.get("id"), c.get("category")) for c in courses
           if c.get("category") not in allowed]
    assert not bad, f"以下课程的 category 非法（应为 school/outside）: {bad}"


def test_registry_aliases_are_lists(courses):
    """每门课的 aliases 必须是 list（供收件箱按文件名识别课程）。"""
    for c in courses:
        al = c.get("aliases")
        assert al is None or isinstance(al, list), (
            f"{c.get('id')} 的 aliases 应为 list，"
            f"实际 {type(al).__name__}: {al!r}")
        if isinstance(al, list):
            for a in al:
                assert isinstance(a, str) and len(a) >= 2, (
                    f"{c.get('id')} 的别名 {a!r} 过短（单字会误匹配）")


def test_registry_outside_courses_use_insert_prefix(courses):
    """约定：校外课的 id 统一以 `insert-` 前缀，便于与校内课区分。

    理由：校内外课程要分开存放/检索，靠 id 前缀一眼能区分。
    """
    for c in courses:
        if c.get("category") == "outside":
            cid = c.get("id", "")
            assert cid.startswith("insert-"), (
                f"校外课 id 应以 insert- 开头，实际 {cid!r}")


@pytest.mark.parametrize("cid_field", ["id"])
def test_registry_each_course_is_findable(summarize, courses, cid_field):
    """每门注册的课程都能被 find_course 按 id 找到。"""
    for c in courses:
        cid = c.get(cid_field)
        if not cid:
            continue
        found = summarize.find_course(courses, cid)
        assert found is not None, f"find_course 找不到 {cid}"
        assert found["id"] == cid


def test_registry_prompt_files_exist(root, courses):
    """每门课注册的提示词文件都必须真实存在。

    ★ 为什么允许缺失时只报一次而不是每门课报一次：
      缺失的文件名会列在一条断言消息里，一眼看全。
    """
    missing = []
    for c in courses:
        rel = c.get("prompt")
        if not rel:
            continue
        if not (root / rel).is_file():
            missing.append(f"{c.get('id')} -> {rel}")
    assert not missing, (
        "以下课程的提示词文件不存在（可从 prompts/courses/_template.md 复制）:\n  "
        + "\n  ".join(missing))


def test_registry_language_values_are_known(courses):
    """language 只能是 zh / auto / en 这类已知值。

    ★ 背景（真实教训）：含外语的课程必须标 auto。
      若强制 zh，外语段会被硬解成"看起来通顺但全是幻觉"的中文。
      本测试不针对某门课，只保证值合法 —— 具体哪门课用 auto 由用户决定。
    """
    allowed = {"zh", "auto", "en", "ja", "ko", "yue"}
    bad = [(c.get("id"), c.get("language")) for c in courses
           if c.get("language") is not None and c.get("language") not in allowed]
    assert not bad, f"以下课程的 language 非法: {bad}"


def test_unknown_course_returns_none(summarize, courses):
    """不存在的课程 id 应返回 None（而不是抛异常或返回错误对象）。"""
    assert summarize.find_course(courses, "__not_a_course__") is None


# =====================================================================
# 二、逻辑测试：用合成数据，与磁盘配置无关
# =====================================================================
@pytest.mark.parametrize("raw,expected", [
    # ★ 实测踩过：行内列表未被解析 → 下游 set(字符串) 逐字符拆分
    #    结果「某课程2.m4a」因含单个字被误判成另一门课
    ('["高等数学", "高数"]', ["高等数学", "高数"]),
    ("[a, b, c]", ["a", "b", "c"]),
    ("['x', 'y']", ["x", "y"]),
    ("[]", []),
    # 逗号后无空格、值内含空格
    ('["考研数学","考研"]', ["考研数学", "考研"]),
    ('["a b", "c"]', ["a b", "c"]),
    # 非列表值仍走标量解析
    ("zh", "zh"),
    ("auto   # 注释", "auto"),
])
def test_parse_value_handles_inline_list(summarize, raw, expected):
    """YAML 值解析必须支持行内列表 `[a, b, c]`。

    ★ 为什么重要：`aliases` 字段用了行内列表，若被当成字符串，
    `set(aliases)` 会把字符串**逐字符拆开**，导致课程识别完全错乱。
    """
    got = summarize._parse_value(raw)
    assert got == expected, f"_parse_value({raw!r}) = {got!r}，期望 {expected!r}"


def test_find_course_by_id(summarize, sample_courses):
    """按 id 能精确找到课程。"""
    got = summarize.find_course(sample_courses, "calc-2")
    assert got is not None and got["name"] == "高等数学（下）"


def test_find_course_is_exact_id_only(summarize, sample_courses):
    """★ 契约：find_course **只按 id 精确匹配**，不解析别名。

    文档意义：别名 → 课程 的解析在 `watch_inbox.detect_course()` 里
    （收件箱按文件名猜课程）。调用方不要指望 find_course 能按别名找。
    这条测试把这个边界钉住，避免以后有人改 find_course 的语义。
    """
    assert summarize.find_course(sample_courses, "高数") is None
    assert summarize.find_course(sample_courses, "高等数学") is None
    assert summarize.find_course(sample_courses, "calc-2") is not None


def test_aliases_do_not_collide_across_courses(sample_courses):
    """同一个别名不应同时属于两门课（否则识别结果不确定）。"""
    owner = {}
    for c in sample_courses:
        for a in (c.get("aliases") or []):
            owner.setdefault(a, []).append(c["id"])
    dup = {a: ids for a, ids in owner.items() if len(ids) > 1}
    assert not dup, f"以下别名被多门课共用，识别会有歧义: {dup}"


# =====================================================================
# 三、示例模板（公开）必须自洽
# =====================================================================
def test_example_registry_is_usable(example_courses):
    """公开的 courses.example.yaml 必须是一份**能用**的示例。

    检查：至少一门课、字段齐全、分类合法、outside 用 insert- 前缀。
    （不检查它的 prompt 文件是否存在 —— 示例里引用的是"让你自己去建"的文件。）
    """
    assert len(example_courses) >= 1, "示例课表是空的"

    for c in example_courses:
        assert c.get("id"), f"示例课程缺少 id: {c}"
        assert c.get("name"), f"示例课程 {c.get('id')} 缺少 name"
        assert c.get("prompt"), f"示例课程 {c.get('id')} 缺少 prompt"
        assert c.get("category") in ("school", "outside"), (
            f"示例课程 {c.get('id')} 的 category 非法")


# =====================================================================
# 四、YAML 解析的边缘情况（实测踩过的 bug）
# =====================================================================
@pytest.mark.parametrize("raw,expected", [
    # ★ 实测踩过：配置里写 `language: auto   # 说明`
    #   未剥离注释时会被解析成整串，导致 --language 收到非法值
    ("auto                 # 中英混排的课必须用 auto", "auto"),
    ("zh", "zh"),
    ("  zh  ", "zh"),
    ('"quoted value"  # 注释', "quoted value"),
    ("'single'  # 注释", "single"),
    ('"has # inside"', "has # inside"),
    # URL 里的 # 前没有空白，不应被当作注释
    ("https://example.com/#frag", "https://example.com/#frag"),
    ("a#b", "a#b"),
    # 值内部的 # 且前面有空白 —— 按 YAML 规范作注释处理
    ("value # comment", "value"),
])
def test_unquote_strips_inline_comments(summarize, raw, expected):
    """YAML 值解析必须剥离行尾注释。

    参数化后每组用例各自独立报告，能一眼看出是哪种情况坏了。
    """
    got = summarize._unquote(raw)
    assert got == expected, f"_unquote({raw!r}) = {got!r}，期望 {expected!r}"
