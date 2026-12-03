# -*- coding: utf-8 -*-
"""
提示词拼接的测试。

被测对象：summarize.py 的 build_system_prompt / build_user_prompt

夹具来自 conftest.py：
  summarize  —— 已加载的 summarize 模块（scope=session，只加载一次）
  root       —— 项目根 Path

对应手搓版 run_tests.py 的「2. 提示词拼接」「3. 用户提示词 / 多段合并」。
"""
import glob

import pytest


# =====================================================================
# 系统提示词 = base.md + 课程包
# =====================================================================
def test_system_prompt_composition(summarize, root):
    """系统提示词 = base.md + 课程包，且顺序正确。

    ★ 用公开的 `_template.md` 当课程包 —— 不依赖任何用户的真实课程。
    """
    course = {"prompt": "prompts/courses/_template.md"}
    prompt, sources = summarize.build_system_prompt(str(root), course)

    assert len(sources) == 2, f"应有 2 个来源，实际 {len(sources)}"
    assert "base.md" in sources[0], f"第一个来源应为 base.md: {sources}"
    assert "_template.md" in sources[1], f"第二个来源应为课程包: {sources}"

    # base 的内容在前，课程包在后
    i_base = prompt.find("课堂录音转写稿整理")
    # 课程包首行标题（从文件里读，不写死课程名）
    tpl = (root / "prompts" / "courses" / "_template.md").read_text(encoding="utf-8")
    first_heading = next((l.strip() for l in tpl.splitlines()
                          if l.strip().startswith("#")), None)
    assert first_heading, "模板文件里没有一级标题"
    i_course = prompt.find(first_heading)
    assert i_base >= 0, "缺少 base 内容"
    assert i_course >= 0, "缺少课程包内容"
    assert i_base < i_course, "base 应排在课程包之前"

    # ★ 关键规则必须存在（防止重构时被误删）
    for key in ("不要编造", "此处录音不清", "口语省略式", "外语"):
        assert key in prompt, f"系统提示词缺少关键要求: {key}"


def test_system_prompt_without_course(summarize, root):
    """不指定课程时，只有 base.md（不含任何课程包内容）。

    判据说明：不能用具体**课程名**做判据 —— base.md 里本来就有举例说明。
    课程包的独有标记是形如 `# 课程专属：<名称>` 的一级标题。
    """
    prompt, sources = summarize.build_system_prompt(str(root), None)
    assert sources == ["prompts/base.md"], f"来源应为仅 base: {sources}"

    assert "# 课程专属：" not in prompt, "出现了课程包章节标记"

    # 逐门课的提示词首行标题都不应出现（模板文件 _*.md 不参与拼接）
    for path in glob.glob(str(root / "prompts" / "courses" / "*.md")):
        import os
        if os.path.basename(path).startswith("_"):
            continue
        with open(path, encoding="utf-8") as f:
            first_heading = next(
                (l.strip() for l in f if l.strip().startswith("#")), None)
        if first_heading:
            assert first_heading not in prompt, (
                f"未指定课程却出现了课程包标题: {first_heading}")


def test_missing_course_prompt_is_reported(summarize, root):
    """课程提示词文件缺失时要明确报告，而不是静默忽略。"""
    prompt, sources = summarize.build_system_prompt(
        str(root), {"prompt": "prompts/courses/__not_exist__.md"})
    assert any("缺失" in s for s in sources), (
        f"应报告文件缺失，实际来源: {sources}")
    assert "警告" in prompt, "应在提示词中留下警告"


# =====================================================================
# 用户提示词：单份
# =====================================================================
def test_user_prompt_single(summarize):
    """单份转写稿：走普通模板，不出现多段措辞。"""
    p = summarize.build_user_prompt(["这是转写稿内容"])
    assert "这是转写稿内容" in p, "正文未包含"
    assert "多段" not in p and "片段" not in p, "单份不应出现多段措辞"
    assert "========== 转写稿开始 ==========" in p, "缺少开始标记"
    assert "========== 转写稿结束 ==========" in p, "缺少结束标记"


# =====================================================================
# 用户提示词：多段合并
# =====================================================================
def test_user_prompt_multi_merge(summarize):
    """多份转写稿：必须声明是同一门课，要求合并成一份笔记。"""
    p = summarize.build_user_prompt(
        ["第一段正文", "第二段正文"],
        ["part1.txt", "part2.txt"],
        ["约2-3分钟"])

    # 关键措辞
    assert "同一次课" in p, "未声明是同一门课"
    assert "一份" in p, "未要求合并成一份"
    assert "不要为每个片段单独分节" in p, "未禁止分节"

    # 片段边界
    assert "片段 1/2" in p and "片段 2/2" in p, "未标注片段编号"
    assert "part1.txt" in p and "part2.txt" in p, "未标注片段文件名"

    # 缺失标注：模板是「缺失约 {值}」，
    # 所以值是「约2-3分钟」时会生成「缺失约 约2-3分钟」（值自带"约"字，属正常）
    assert "缺失约 约2-3分钟" in p, "未标注段间缺失"
    assert "【录制中断" in p, "缺少标注标记"

    # 两段正文都在
    assert "第一段正文" in p and "第二段正文" in p, "正文缺失"


def test_user_prompt_multi_without_gap(summarize):
    """多段但未提供 gap 时，不应出现缺失**标注**。

    注意区分两件事：
      - 模板叙述文字里有"因录制中断被分成了 N 个片段"（正常，必须有）
      - 缺失标注是带方括号的 "【录制中断：此处缺失约 ...】"（无 gap 时不应有）
    """
    p = summarize.build_user_prompt(["A", "B"], None, None)
    assert "【录制中断" not in p, "未给 gap 却出现缺失标注"
    assert "缺失约" not in p, "未给 gap 却出现缺失说明"
    assert "片段 1/2" in p, "未标注片段编号"        # 默认名字


# =====================================================================
# gap_notes 的类型契约
# =====================================================================
def test_gap_notes_type_contract(summarize):
    """gap_notes 接受 None / str / list，其它类型要明确报错。"""
    # 字符串应被当作单元素列表
    p = summarize.build_user_prompt(["A", "B"], None, "3分钟")
    assert "缺失约 3分钟" in p, "字符串形式的 gap 未被处理"

    # 非法类型要报错（而不是静默产生奇怪结果）
    with pytest.raises(TypeError):
        summarize.build_user_prompt(["A", "B"], None, 123)
