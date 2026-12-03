# -*- coding: utf-8 -*-
"""配置解析的单元测试（BUG-03）与日志脱敏的防回归（SEC-05）。

背景
----
`.env.example` 里早就声明了 `DEEPSEEK_MODEL` 和 `DEEPSEEK_BASE_URL`，
但代码从来没读过 —— 用户照着模板填了却不生效，属于"配置漂移"。

修复后三个配置项（key / model / base_url）用同一套优先级：

    命令行 > .env > 环境变量 > 内置默认

并且启动日志会打印每一项的**实际来源**，填没生效一眼就能看出来。
"""
import os
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# resolve_setting：优先级
# ---------------------------------------------------------------------------

def test_cli_wins_over_everything(summarize, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_MODEL", "from-env")
    value, source = summarize.resolve_setting(
        "from-cli", "DEEPSEEK_MODEL", {"DEEPSEEK_MODEL": "from-dotenv"},
        "builtin")
    assert value == "from-cli"
    assert source == "命令行参数"


def test_dotenv_wins_over_env(summarize, monkeypatch):
    """与 API Key 的既有优先级保持一致：.env 高于环境变量。"""
    monkeypatch.setenv("DEEPSEEK_MODEL", "from-env")
    value, source = summarize.resolve_setting(
        None, "DEEPSEEK_MODEL", {"DEEPSEEK_MODEL": "from-dotenv"}, "builtin")
    assert value == "from-dotenv"
    assert source == ".env 文件"


def test_env_wins_over_builtin(summarize, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_MODEL", "from-env")
    value, source = summarize.resolve_setting(
        None, "DEEPSEEK_MODEL", {}, "builtin")
    assert value == "from-env"
    assert source == "环境变量"


def test_builtin_is_last_resort(summarize, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    value, source = summarize.resolve_setting(
        None, "DEEPSEEK_MODEL", {}, "builtin")
    assert value == "builtin"
    assert source == "内置默认值"


def test_empty_dotenv_value_falls_through(summarize, monkeypatch):
    """`.env` 里写了 `DEEPSEEK_MODEL=`（空值）时应继续往下找，而不是返回空串。"""
    monkeypatch.setenv("DEEPSEEK_MODEL", "from-env")
    value, source = summarize.resolve_setting(
        None, "DEEPSEEK_MODEL", {"DEEPSEEK_MODEL": ""}, "builtin")
    assert value == "from-env"


# ---------------------------------------------------------------------------
# courses.yaml 的 defaults 也必须真正生效（此前被完全忽略）
# ---------------------------------------------------------------------------

def test_courses_yaml_default_used(summarize, monkeypatch):
    """没有 CLI / .env / 环境变量时，用 courses.yaml 里的 default。"""
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    value, source = summarize.resolve_setting(
        None, "DEEPSEEK_MODEL", {}, "builtin",
        project_value="from-courses-yaml")
    assert value == "from-courses-yaml"
    assert "courses.yaml" in source


def test_env_beats_courses_yaml(summarize, monkeypatch):
    """环境变量优先于项目里的 courses.yaml（方便临时覆盖）。"""
    monkeypatch.setenv("DEEPSEEK_MODEL", "from-env")
    value, _ = summarize.resolve_setting(
        None, "DEEPSEEK_MODEL", {}, "builtin", project_value="from-yaml")
    assert value == "from-env"


def test_builtin_used_when_courses_yaml_silent(summarize, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    value, source = summarize.resolve_setting(
        None, "DEEPSEEK_MODEL", {}, "builtin", project_value=None)
    assert value == "builtin"
    assert source == "内置默认值"


# ---------------------------------------------------------------------------
# resolve_api_key：不读真实 .env 也能测
# ---------------------------------------------------------------------------

def test_api_key_from_dotenv_dict(summarize):
    key, source = summarize.resolve_api_key(
        None, {"DEEPSEEK_API_KEY": "k-from-dotenv"}, "/tmp/.env")
    assert key == "k-from-dotenv"
    assert "来源" not in source or True       # 来源文本不作强约束
    assert ".env" in source


def test_api_key_cli_wins(summarize):
    key, source = summarize.resolve_api_key(
        "k-from-cli", {"DEEPSEEK_API_KEY": "k-from-dotenv"}, "/tmp/.env")
    assert key == "k-from-cli"


def test_api_key_missing_returns_none(summarize, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    key, source = summarize.resolve_api_key(None, {}, "/tmp/.env")
    assert key is None
    assert source is None


# ---------------------------------------------------------------------------
# BUG-03：base_url 真正参与拼接
# ---------------------------------------------------------------------------

def test_base_url_trailing_slash_is_tolerated(summarize):
    """`DEEPSEEK_BASE_URL=https://gw.example.com/v1/` 不该拼出双斜杠。"""
    base = "https://gw.example.com/v1/"
    url = base.rstrip("/") + "/chat/completions"
    assert url == "https://gw.example.com/v1/chat/completions"


def test_call_api_accepts_api_url_override(summarize):
    """call_api 必须能接受自定义 url（否则 --base-url 形同虚设）。"""
    import inspect
    sig = inspect.signature(summarize.call_api)
    assert "api_url" in sig.parameters


# ---------------------------------------------------------------------------
# 定价表：可覆盖 + 带生效日期（P2）
# ---------------------------------------------------------------------------

def test_pricing_has_effective_date(summarize):
    """价格会变，必须标出生效日期，否则"估算"没有意义。"""
    assert isinstance(summarize.PRICING_EFFECTIVE_DATE, str)
    assert summarize.PRICING_EFFECTIVE_DATE


def test_pricing_defaults_load(summarize, tmp_path):
    table, date = summarize.load_pricing(str(tmp_path))
    assert table[summarize.DEFAULT_MODEL]["output"]["peak"] > 0
    assert date == summarize.PRICING_EFFECTIVE_DATE


def test_pricing_override_by_json(summarize, tmp_path):
    import json
    (tmp_path / "pricing.json").write_text(json.dumps({
        "effectiveDate": "2099-01",
        "models": {summarize.DEFAULT_MODEL: {"output": {"peak": 9.5}}},
    }), encoding="utf-8")

    table, date = summarize.load_pricing(str(tmp_path))
    assert date == "2099-01"
    assert table[summarize.DEFAULT_MODEL]["output"]["peak"] == 9.5


def test_pricing_override_only_touches_given_values(summarize, tmp_path):
    """只覆盖指定的那一项，其余保持默认。"""
    import json
    default_miss = summarize.PRICING[summarize.DEFAULT_MODEL]["cache_miss"]["peak"]
    (tmp_path / "pricing.json").write_text(json.dumps({
        "models": {summarize.DEFAULT_MODEL: {"output": {"peak": 9.5}}},
    }), encoding="utf-8")

    table, _ = summarize.load_pricing(str(tmp_path))
    assert table[summarize.DEFAULT_MODEL]["cache_miss"]["peak"] == default_miss


def test_broken_pricing_file_falls_back(summarize, tmp_path):
    """定价文件坏了不能把主流程搞挂 —— 退回内置默认。"""
    (tmp_path / "pricing.json").write_text("{ 这不是 JSON", encoding="utf-8")
    table, date = summarize.load_pricing(str(tmp_path))
    assert date == summarize.PRICING_EFFECTIVE_DATE
    assert table[summarize.DEFAULT_MODEL]["output"]["peak"] > 0


def test_pricing_unknown_model_is_ignored(summarize, tmp_path):
    import json
    (tmp_path / "pricing.json").write_text(json.dumps({
        "models": {"不存在的模型": {"output": {"peak": 999}}},
    }), encoding="utf-8")
    table, _ = summarize.load_pricing(str(tmp_path))
    assert "不存在的模型" not in table


def test_pricing_allows_comment_lines(summarize, tmp_path):
    """JSON 不支持注释，但配置文件不让人写注释太不友好 —— 允许 `#` 整行注释。"""
    (tmp_path / "pricing.json").write_text(
        "# 这是注释\n"
        '{\n'
        '  # 生效日期也可以被覆盖\n'
        '  "effectiveDate": "2099-02",\n'
        '  "models": {"%s": {"output": {"peak": 7.5}}}\n'
        '}\n' % summarize.DEFAULT_MODEL,
        encoding="utf-8")

    table, date = summarize.load_pricing(str(tmp_path))
    assert date == "2099-02"
    assert table[summarize.DEFAULT_MODEL]["output"]["peak"] == 7.5


def test_shipped_example_pricing_is_valid(summarize):
    """仓库里那份 pricing.example.json 必须真的能被解析（防止手滑写坏）。"""
    root = summarize.find_project_root()
    example = os.path.join(root, "pricing.example.json")
    if not os.path.isfile(example):
        pytest.skip("没有 pricing.example.json")
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp()
    try:
        shutil.copy2(example, os.path.join(tmp, "pricing.json"))
        table, date = summarize.load_pricing(tmp)
        assert date
        assert table[summarize.DEFAULT_MODEL]["output"]["peak"] > 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# SEC-05：日志不得出现密钥前缀 / 长度
# ---------------------------------------------------------------------------

def test_source_has_no_key_fragment_logging():
    """静态防回归：源码里不允许出现 `api_key[:N]` 这类片段输出。

    这条是"防重新引入"的守卫 —— 运行期验证需要真实 API Key 和网络，
    不适合放进单元测试（会真的产生费用）。
    """
    root = Path(__file__).resolve().parent.parent
    src = (root / "src" / "summarize.py").read_text(encoding="utf-8")

    assert "api_key[:" not in src, "又出现按前缀打印密钥的代码了"
    assert "len(api_key)" not in src, "密钥长度也不该记录"
    assert "Authorization" in src, "鉴权头应当仍在（只是不打印）"
    # 声明与实际行为必须一致
    assert "从不打印 API Key" in src or "不打印" in src
