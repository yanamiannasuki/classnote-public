# -*- coding: utf-8 -*-
"""`summarize.main()` 主流程级测试：配置必须真的传到 `call_api()`。

为什么需要这一层
----------------
之前只写了两个"看起来对"的测试：
  · 在测试里拼一次 URL —— 不能证明生产代码生效；
  · 检查 `call_api` 签名里有 `api_url` —— 不能证明主流程会传。
结果就是 `--base-url` 被**计算并打印**了，实际请求却仍走默认地址。
这种"只测了零件、没测接线"的测试会一直陪跑，所以这里改成测**主流程实际传给
`call_api` 的参数**。

测试约束（补缺口任务书第 0 节）
------------------------------
* 不访问真实 DeepSeek API：`call_api` 全部 mock；
* 不读取真实 `.env`：把 `find_project_root()` 指向 tmp_path，dotenv 自然指向空目录；
* 不启动 GPU、不开浏览器；
* 只用明确的假 Key。
"""
import sys

import pytest


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_project(tmp_path, monkeypatch, summarize):
    """在临时目录造一个最小项目根，把 summarize 的路径解析指过去。"""
    root = tmp_path / "proj"
    (root / "transcripts" / "demo").mkdir(parents=True)
    transcript = root / "transcripts" / "demo" / "lecture.txt"
    transcript.write_text("老师：这节课讲三个问题。\n" * 80, encoding="utf-8")

    (root / "courses.yaml").write_text(
        "defaults:\n"
        "  language: zh\n"
        "courses:\n"
        "  - id: demo\n"
        "    data_dir: 演示课\n"
        "    name: 演示课\n"
        "    category: school\n",
        encoding="utf-8")

    monkeypatch.setattr(summarize, "find_project_root", lambda: str(root))
    for var in ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL"):
        monkeypatch.delenv(var, raising=False)

    return {"root": root, "transcript": transcript}


@pytest.fixture
def captured_call(monkeypatch, summarize):
    """把 call_api 换成记录器，返回一个最小合法响应。"""
    captured = {}

    def fake_call_api(api_key, model, system, user, max_tokens, temperature,
                      **kwargs):
        captured.update({
            "api_key": api_key,
            "model": model,
            "max_tokens": max_tokens,
        })
        captured.update(kwargs)
        return {
            "choices": [{"message": {"content": "# 演示笔记\n\nmock 生成的内容。\n"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }

    monkeypatch.setattr(summarize, "call_api", fake_call_api)
    return captured


def run_main(summarize, monkeypatch, fake_project, out_path,
             extra=None, use_cli_key=True):
    """按真实入口方式跑 main()：它自己读 sys.argv，不吃参数。"""
    argv = [
        str(fake_project["transcript"]),
        "--course", "demo",
        "--out", str(out_path),
    ]
    if use_cli_key:
        argv += ["--api-key", "fake-api-key-for-tests-only"]
    argv += list(extra or [])
    monkeypatch.setattr(sys, "argv", ["summarize.py"] + argv)
    return summarize.main()


# ---------------------------------------------------------------------------
# 1. CLI 的 --base-url 必须传到 call_api
# ---------------------------------------------------------------------------

def test_cli_base_url_reaches_call_api(summarize, monkeypatch, fake_project,
                                       captured_call, tmp_path):
    code = run_main(summarize, monkeypatch, fake_project, tmp_path / "note.md",
                    ["--base-url", "https://gateway.example/v1/"])

    assert code == 0, "主流程应正常结束"
    assert "api_url" in captured_call, "call_api 没有收到 api_url 参数"
    assert captured_call["api_url"] == "https://gateway.example/v1/chat/completions", \
        "自定义 Base URL 没有真正生效（只打印不传参）"


def test_trailing_slash_is_normalized(summarize, monkeypatch, fake_project,
                                      captured_call, tmp_path):
    run_main(summarize, monkeypatch, fake_project, tmp_path / "note.md",
             ["--base-url", "https://gw.example.com/v1/"])
    assert captured_call["api_url"] == "https://gw.example.com/v1/chat/completions"
    assert "//chat/completions" not in captured_call["api_url"]


# ---------------------------------------------------------------------------
# 2. .env 里的 DEEPSEEK_BASE_URL 也走同一条通路
# ---------------------------------------------------------------------------

def test_dotenv_base_url_reaches_call_api(summarize, monkeypatch, fake_project,
                                          captured_call, tmp_path):
    (fake_project["root"] / ".env").write_text(
        "DEEPSEEK_API_KEY=fake-dotenv-key-0000\n"
        "DEEPSEEK_BASE_URL=https://dotenv.example.com\n",
        encoding="utf-8")

    code = run_main(summarize, monkeypatch, fake_project, tmp_path / "note.md",
                    use_cli_key=False)
    assert code == 0
    assert captured_call["api_url"] == "https://dotenv.example.com/chat/completions"
    assert captured_call["api_key"] == "fake-dotenv-key-0000", \
        "应使用临时 .env 里的假 Key"


def test_dotenv_model_reaches_call_api(summarize, monkeypatch, fake_project,
                                       captured_call, tmp_path):
    (fake_project["root"] / ".env").write_text(
        "DEEPSEEK_API_KEY=sk-fake\nDEEPSEEK_MODEL=model-from-dotenv\n",
        encoding="utf-8")
    code = run_main(summarize, monkeypatch, fake_project, tmp_path / "note.md",
                    use_cli_key=False)
    assert code == 0
    assert captured_call["model"] == "model-from-dotenv"


# ---------------------------------------------------------------------------
# 3. 默认行为不能变
# ---------------------------------------------------------------------------

def test_default_base_url_is_official(summarize, monkeypatch, fake_project,
                                      captured_call, tmp_path):
    run_main(summarize, monkeypatch, fake_project, tmp_path / "note.md")
    assert captured_call["api_url"] == summarize.API_URL
    assert captured_call["api_url"] == "https://api.deepseek.com/chat/completions"


def test_default_model_is_builtin(summarize, monkeypatch, fake_project,
                                  captured_call, tmp_path):
    run_main(summarize, monkeypatch, fake_project, tmp_path / "note.md")
    assert captured_call["model"] == summarize.DEFAULT_MODEL


# ---------------------------------------------------------------------------
# 4. 确认 model 没被 URL 修复带坏
# ---------------------------------------------------------------------------

def test_cli_model_and_base_url_together(summarize, monkeypatch, fake_project,
                                         captured_call, tmp_path):
    run_main(summarize, monkeypatch, fake_project, tmp_path / "note.md",
             ["--model", "model-from-cli", "--base-url", "https://gw.example/v1"])
    assert captured_call["model"] == "model-from-cli"
    assert captured_call["api_url"] == "https://gw.example/v1/chat/completions"


def test_note_is_written_with_mock_content(summarize, monkeypatch, fake_project,
                                           captured_call, tmp_path):
    """顺带确认主流程真的把笔记写出来了（不是提前 return）。"""
    out = tmp_path / "note.md"
    assert run_main(summarize, monkeypatch, fake_project, out) == 0
    assert out.is_file()
    assert "演示笔记" in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. 解释性测试：不传就会退回默认地址，所以主流程必须显式传
# ---------------------------------------------------------------------------

def test_call_api_api_url_param_defaults_to_none(summarize):
    import inspect
    sig = inspect.signature(summarize.call_api)
    assert sig.parameters["api_url"].default is None
