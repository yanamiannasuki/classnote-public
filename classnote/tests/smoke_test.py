#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
冒烟测试（smoke test）—— **零依赖，不需要 pytest**。

用途
----
给"不想安装 pytest 的人"一条验证路径：只要 Python 能跑就能执行。

    python tests/smoke_test.py

覆盖范围（只测最关键的几件事）
--------------------
  1. courses.yaml 能被解析，6 门课程齐全
  2. 系统提示词能拼接（base.md + 课程包）
  3. 时间戳转换正确（SRT 格式）
  4. 多段合并的提示词能生成
  5. .env 确实被 gitignore（安全底线）

完整测试（27+ 用例）请用 pytest：
    .venv\\Scripts\\python.exe -m pytest

设计说明
--------
本文件**有意不加大而全的覆盖** —— 那是 pytest 版的职责。
它只做"快速自检"：改完代码后 1 秒内知道核心功能有没有被弄坏。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
sys.path.insert(0, SRC)

_failures = []


def check(cond, label):
    if cond:
        print(f"  ✅ {label}")
    else:
        print(f"  ❌ {label}")
        _failures.append(label)


def main():
    print("=" * 68)
    print("冒烟测试（零依赖）")
    print("=" * 68)
    print()

    # ---- 1. 加载模块 ----
    import importlib.util

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    print("[1] 模块加载")
    try:
        summarize = load("smoke_summarize", os.path.join(SRC, "summarize.py"))
        check(True, "summarize.py 可加载")
    except Exception as e:
        check(False, f"summarize.py 加载失败: {e}")
        return 1

    try:
        j2f = load("smoke_j2f", os.path.join(SRC, "json_to_formats.py"))
        check(True, "json_to_formats.py 可加载")
    except Exception as e:
        check(False, f"json_to_formats.py 加载失败: {e}")
        j2f = None
    print()

    # ---- 2. 课程注册表 ----
    print("[2] 课程注册表")
    courses_yaml = os.path.join(ROOT, "courses.yaml")
    if not os.path.isfile(courses_yaml):
        print("  ⏭️ 跳过 —— 还没有 courses.yaml（首次使用时的正常状态）")
        print("     用法：copy courses.example.yaml courses.yaml")
        print()
    else:
        try:
            defaults, courses = summarize.parse_courses_yaml(courses_yaml)
            # 不硬编码课程数量/名称 —— 每个用户的课表不同
            check(len(courses) >= 1, f"至少注册了 1 门课（实际 {len(courses)}）")
            for key in ("whisper_model", "compute_type", "device",
                        "language", "summary_model"):
                check(key in defaults, f"defaults 含 {key}")
            # ★ 行内列表必须解析成 list（实测踩过的 bug）
            al = courses[0].get("aliases")
            check(al is None or isinstance(al, list),
                  f"aliases 应为 list 或省略（实际 {type(al).__name__}）")
            # 每门课的字段完整性
            missing_field = [c.get("id", "<无id>") for c in courses
                             if not all(k in c for k in ("id", "name", "prompt"))]
            check(not missing_field,
                  f"每门课都有 id/name/prompt（缺失: {missing_field}）")
        except Exception as e:
            check(False, f"解析失败: {e}")
        print()

    # ---- 3. 提示词拼接 ----
    print("[3] 提示词拼接")
    try:
        # ★ 用公开的 _template.md 当课程包，不依赖任何用户的真实课程
        prompt, sources = summarize.build_system_prompt(
            ROOT, {"prompt": "prompts/courses/_template.md"})
        check(len(sources) == 2, f"base + 课程包 两个来源（实际 {len(sources)}）")
        check("课堂录音转写稿整理" in prompt, "含 base 内容")
        check("# 课程专属：" in prompt, "含课程包内容")
    except Exception as e:
        check(False, f"拼接失败: {e}")

    try:
        p = summarize.build_user_prompt(["A", "B"], None, None)
        check("片段 1/2" in p, "多段提示词标注了片段编号")
        check("一份" in p, "多段提示词要求合并成一份")
    except Exception as e:
        check(False, f"多段提示词失败: {e}")
    print()

    # ---- 4. 时间戳 ----
    print("[4] 时间戳")
    if j2f:
        cases = [(0.0, "00:00:00,000"),
                 (60.0, "00:01:00,000"),
                 (3600.0, "01:00:00,000")]
        ok = all(j2f.fmt_srt_time(s) == w for s, w in cases)
        check(ok, "SRT 时间格式正确（含跨分/跨小时）")

        segs = [{"start": 0.0, "end": 2.0, "text": "甲"},
                {"start": 2.0, "end": 4.0, "text": "乙"}]
        srt = j2f.segments_to_srt(segs)
        check(srt.count("-->") == 2, "段落 → SRT 段数一致")
    else:
        check(False, "跳过（模块未加载）")
    print()

    # ---- 5. 安全底线 ----
    print("[5] 安全底线")
    gi = os.path.join(ROOT, ".gitignore")
    if os.path.isfile(gi):
        with open(gi, encoding="utf-8") as f:
            lines = [l.strip() for l in f
                     if l.strip() and not l.strip().startswith("#")]
        joined = "\n".join(lines)
        check(".env" in joined, ".env 在 .gitignore 中")
        check("*.key" in joined, "*.key 在 .gitignore 中")
    else:
        check(False, ".gitignore 缺失")
    print()

    # ---- 结果 ----
    print("=" * 68)
    if _failures:
        print(f"结果: {len(_failures)} 项失败")
        for f in _failures:
            print(f"  ❌ {f}")
        print()
        print("完整测试请运行: .venv\\Scripts\\python.exe -m pytest")
        return 1
    print("结果: 冒烟测试全部通过 ✅")
    print("完整测试请运行: .venv\\Scripts\\python.exe -m pytest")
    return 0


if __name__ == "__main__":
    sys.exit(main())
