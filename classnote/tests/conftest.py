# -*- coding: utf-8 -*-
"""
pytest 共享夹具（conftest.py）。

pytest 会自动读取本文件，无需任何 import —— 只要测试函数的参数名
与下面某个夹具同名，pytest 就会自动注入它。

这解决了手搓版 run_tests.py 的最大痛点：
每个测试都要重复这几行：
    sum_mod = load_module("summarizeN", os.path.join(SRC, "summarize.py"))
    _, courses = sum_mod.parse_courses_yaml(os.path.join(ROOT, "courses.yaml"))
"""
import importlib.util
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------
# conftest.py 位于 tests/，所以上两级就是项目根
ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
DATA = ROOT / "data"
PROMPTS = ROOT / "prompts"

# 课程注册表：真实配置（个人课表，不进版本库）与示例模板（公开）
COURSES_YAML = ROOT / "courses.yaml"
COURSES_EXAMPLE = ROOT / "courses.example.yaml"

# pytest.ini 里的 `pythonpath = src` 已处理导入路径，
# 这里再兜一层，保证从任何目录运行都能 import src 下的模块
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# ---------------------------------------------------------------------
# 工具函数（不是夹具，但测试里可以直接 import 用）
# ---------------------------------------------------------------------
def load_module(name, path):
    """按文件路径加载模块，避免依赖 sys.path 与模块名。

    为什么要这样做：src/ 下的脚本文件名（如 summarize.py）很通用，
    而本项目需要精确指定"加载的就是这个文件"。
    """
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------
@pytest.fixture(scope="session")
def root():
    """项目根目录。"""
    return ROOT


@pytest.fixture(scope="session")
def summarize():
    """第二环（笔记）模块。

    scope="session" 表示整个测试会话只加载一次 —— 27 个测试不会重复加载。
    """
    return load_module("summarize", SRC / "summarize.py")


@pytest.fixture(scope="session")
def json_to_formats():
    """时间戳 / 格式转换工具模块。"""
    return load_module("json_to_formats", SRC / "json_to_formats.py")


@pytest.fixture(scope="session")
def transcribe():
    """第一环（转写）模块。

    ⚠️ 加载本模块会执行其顶层代码（注册 CUDA DLL 路径 + PyAV 兼容层）。
    这些都是轻量操作，但**不会加载 Whisper 模型**（模型在 main() 里才实例化）。
    若将来把耗时代码挪到顶层，所有依赖本夹具的测试都会变慢 —— 那时应把
    纯函数抽到独立模块。
    """
    return load_module("transcribe", SRC / "transcribe.py")


@pytest.fixture(scope="session")
def courses(summarize):
    """courses.yaml 里注册的全部课程。

    ★ 若用户还没建 courses.yaml（刚 clone 下来的正常状态），
    整个依赖它的测试会被 skip 而不是失败。
    这样公开仓库里 `pytest` 是绿的，新用户不会以为装坏了。
    """
    if not COURSES_YAML.is_file():
        pytest.skip(
            "未找到 courses.yaml —— 这是**首次使用时的正常状态**。\n"
            "  用法：copy courses.example.yaml courses.yaml，"
            "再按自己的课表修改。\n"
            "  （本测试只校验你自己的课程配置，没有配置就无事可测）")
    _, courses = summarize.parse_courses_yaml(str(COURSES_YAML))
    return courses


@pytest.fixture(scope="session")
def course_defaults(summarize):
    """courses.yaml 的 defaults 段。"""
    if not COURSES_YAML.is_file():
        pytest.skip("未找到 courses.yaml（首次使用时正常，见 courses fixture 说明）")
    defaults, _ = summarize.parse_courses_yaml(str(COURSES_YAML))
    return defaults


@pytest.fixture(scope="session")
def example_courses(summarize):
    """courses.example.yaml 里的示例课程（公开模板，任何 clone 都有）。

    用途：不依赖用户个人课表，就能测"课程注册表"的解析与校验逻辑。
    """
    if not COURSES_EXAMPLE.is_file():
        pytest.skip("未找到 courses.example.yaml")
    _, courses = summarize.parse_courses_yaml(str(COURSES_EXAMPLE))
    return courses


# ---------------------------------------------------------------------
# 合成测试数据（不落盘，纯内存）
# ---------------------------------------------------------------------
@pytest.fixture(scope="session")
def sample_courses():
    """一批**虚构**课程，专供测试解析/匹配逻辑。

    ★ 为什么不直接用真实 courses.yaml：
      那是用户的个人课表，不该出现在测试里；而测试需要稳定、可预期的数据。
      用合成数据后，测试与用户配置彻底解耦 —— 用户怎么改课表都不影响测试。
    """
    return [
        {"id": "calc-2", "name": "高等数学（下）", "category": "school",
         "prompt": "prompts/courses/calc-2.md", "language": "zh",
         "aliases": ["高数", "微积分"]},
        {"id": "english", "name": "大学英语（听说）", "category": "school",
         "prompt": "prompts/courses/english.md", "language": "auto",
         "aliases": ["英语", "大英"]},
        {"id": "insert-kaoyan", "name": "考研数学辅导", "category": "outside",
         "prompt": "prompts/courses/insert-kaoyan.md", "language": "zh",
         "aliases": ["考研数学", "考研"]},
    ]
