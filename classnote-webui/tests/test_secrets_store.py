# -*- coding: utf-8 -*-
"""本机 API Key（Windows DPAPI）与「测试连接」的安全边界测试。

防的是什么事故
==============
* **Key 落盘变明文**：`%LOCALAPPDATA%` 下的文件若能直接读出明文，本机任何
  程序（包括用户被诱导运行的脚本）都能顺手拿走付费 Key；
* **状态接口泄露**：设置页只需要知道「配没配 / 来源 / 模型名」，一旦把明文
  或密文回给前端，浏览器缓存、截图、工单就会带出凭据；
* **来源优先级错乱**：UI 里刚保存的 Key 被旧 `.env` 顶掉，用户会遇到
  「刚保存又要重配」「整理报 401」这类无法解释的故障；
* **子进程顺手拿到 Key**：转写、音量归一化、音频体检都不需要 DeepSeek Key，
  一旦 `CLASSNOTE_UI_API_KEY` 出现在它们的环境里，Key 的暴露面就无谓地扩大；
* **连接测试变成 SSRF / 凭据外发**：连接测试会发出
  `Authorization: Bearer <key>`，所以只能发 HTTPS、不能跟随重定向（否则 Key
  会被带到重定向目标主机）、不能指向本机/私有地址（等于把 Key 交给本地代理
  或内网服务）；
* **环境不具备 DPAPI 时直接崩**：非 Windows 或 crypt32 不可用时要给出可操作
  的错误，而不是 `AttributeError` / 未捕获异常 / 静默写坏文件。

测试约束
--------
* 不联网：连接测试用的 `urllib` opener 全部替换成假对象，只断言「请求长什么样」；
* 不碰真实 `%LOCALAPPDATA%`：`secrets_store._path` 钉到 `tmp_path`，用例收尾还会
  校验真实 Key 文件在测试前后字节一致；
* 不使用真实 Key：下面所有常量都是 `sk-test-...` 形式的占位假值；
* 不 sleep：子进程等待、线程调度全部用同步替身，结果确定。
"""
import json
import os
import threading
from types import SimpleNamespace

import pytest

from http_helpers import host_header, json_post_headers, raw_request

# 全是假值；「密文不含明文」这类断言也只认这些占位串。
FAKE_KEY = "sk-test-4f3a9c2b7d1e4f60"
DOTENV_KEY = "sk-dotenv-1111222233334444"
ENV_KEY = "sk-env-5555666677778888"
CHILD_KEY = "sk-child-9999000011112222"

requires_windows = pytest.mark.skipif(
    os.name != "nt",
    reason="DPAPI 与 %LOCALAPPDATA% 相关逻辑只在 Windows 上成立；"
           "非 Windows 的优雅降级由 test_non_windows_* 用例覆盖")


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def isolated_key_store(tmp_path, monkeypatch):
    """把 DPAPI 密文路径钉到 `tmp_path`，绝不读写真实的 `%LOCALAPPDATA%`。

    防的事故：测试在开发机上把用户真实保存的 Key 覆盖或删掉；或者测试读到
    真实 Key 再把它拼进断言信息。用例收尾再比对一次真实文件的字节，确保
    整个测试文件（包括写错的用例）都没有污染真实环境。
    """
    import secrets_store

    key_file = tmp_path / "localappdata" / "classnote" / "deepseek-api-key.dpapi"
    original_path = secrets_store._path
    monkeypatch.setattr(secrets_store, "_path", lambda: str(key_file))
    # 宿主机可能真的导出了 DEEPSEEK_API_KEY；先清掉，优先级断言才只反映测试构造的来源。
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("CLASSNOTE_UI_API_KEY", raising=False)

    localappdata = os.environ.get("LOCALAPPDATA")
    real_file = (os.path.join(localappdata, "classnote", "deepseek-api-key.dpapi")
                 if localappdata else None)

    def _snapshot():
        if real_file is None:
            return None
        try:
            with open(real_file, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    before = _snapshot()
    store = SimpleNamespace(module=secrets_store, file=key_file,
                            original_path=original_path)
    yield store
    assert _snapshot() == before, "测试污染了真实的 %LOCALAPPDATA% Key 文件"


@pytest.fixture
def saved_key(isolated_key_store):
    """已经通过真实 DPAPI 保存了假 Key 的存储根（非 Windows 自动跳过）。"""
    if os.name != "nt":
        pytest.skip("真实 DPAPI 只在 Windows 上可用")
    isolated_key_store.module.save_api_key(FAKE_KEY)
    return isolated_key_store


@pytest.fixture
def jobs_mod():
    import jobs
    return jobs


@pytest.fixture
def summarize_mod(monkeypatch):
    """真实的 summarize 模块，但断掉它对项目 `.env` 的读取。

    本文件要确定性地构造「.env / 环境变量 / UI 保存」三种来源，不能撞上开发机
    上真实的项目 `.env`；同时 `server._get_api_key` 的回退路径通过
    `jobs._import_summarize(root)` 导入该模块，而测试用的假项目根没有 src/，
    所以这里把导入入口固定成已经加载好的模块。
    """
    import summarize
    import server

    monkeypatch.setattr(summarize, "load_project_dotenv", lambda: ({}, None))
    monkeypatch.setattr(server._jobs(), "_import_summarize", lambda root: summarize)
    return summarize


@pytest.fixture
def configured_key(summarize_mod, monkeypatch):
    """让 `_get_api_key` 不碰 DPAPI 也能拿到假 Key（走环境变量回退）。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", FAKE_KEY)
    return FAKE_KEY


@pytest.fixture
def fake_deepseek_http(monkeypatch):
    """假的 urllib opener：记录请求、绝不联网。

    `state["payload"]` 可改响应体；`state["error"]` 非空时 `open()` 抛出它。
    """
    import server

    state = {
        "builds": [],
        "requests": [],
        "error": None,
        "payload": json.dumps(
            {"data": [{"id": "deepseek-flash"}, {"id": "deepseek-chat"}]}
        ).encode("utf-8"),
    }

    class _Response:
        status = 200

        def read(self, n=-1):
            return state["payload"]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Opener:
        def open(self, request, timeout=None):
            state["requests"].append((request, timeout))
            if state["error"] is not None:
                raise state["error"]
            return _Response()

    def _build_opener(*handlers):
        state["builds"].append(handlers)
        return _Opener()

    monkeypatch.setattr(server.urllib.request, "build_opener", _build_opener)
    return state


def _use_settings(monkeypatch, server, base_url="https://api.deepseek.com",
                  model="deepseek-flash", dotenv=None):
    """替换 `server._deepseek_settings`，避免测试去读真实 .env / courses.yaml。"""
    values = (model, base_url, dict(dotenv or {}), "C:/fake-project/.env")
    monkeypatch.setattr(server, "_deepseek_settings", lambda root: values)


# ===========================================================================
# 1. DPAPI 加解密往返（保存 / 读取 / 删除）
# ===========================================================================
# 防的事故：保存流程看似成功，但解密失败或密文被截断 —— 用户以为配好了，
# 实际每次整理仍然"未配置"；或者删除后文件残留，被下一个人/程序读到。

@requires_windows
def test_save_then_load_returns_same_plaintext(isolated_key_store):
    """存进去的假 Key 必须一个字符不差地读回来。"""
    store = isolated_key_store
    store.module.save_api_key(FAKE_KEY)
    assert store.file.is_file(), "保存后应在磁盘上生成密文文件"
    assert store.module.load_api_key() == FAKE_KEY
    assert store.module.api_key_configured() is True


@requires_windows
def test_delete_removes_ciphertext_and_reports_unconfigured(isolated_key_store):
    """删除后读取必须返回 None（=未配置），且重复删除不报错。"""
    store = isolated_key_store
    store.module.save_api_key(FAKE_KEY)

    assert store.module.delete_api_key() is True
    assert not store.file.exists(), "删除后密文文件不应继续存在"
    assert store.module.load_api_key() is None
    assert store.module.api_key_configured() is False
    assert store.module.delete_api_key() is False, "删除不存在的 Key 应返回 False 而不是抛错"


# ===========================================================================
# 2. 密文不是明文
# ===========================================================================
# 防的事故：所谓"加密保存"实际是把明文/Base64 明文写进文件，本机任何进程
# 都能直接 grep 出 sk- 开头的 Key。

@requires_windows
def test_ciphertext_on_disk_contains_no_plaintext(saved_key):
    raw = saved_key.file.read_bytes()
    assert FAKE_KEY.encode("utf-8") not in raw, "落盘内容里出现了明文 Key"
    assert b"sk-test" not in raw, "明文前缀也不允许出现"
    assert raw != FAKE_KEY.encode("utf-8")
    assert len(raw) >= 16, "DPAPI 数据块不可能是这么短的一小段"


@requires_windows
def test_save_replaces_old_key_without_leaving_temp_files(isolated_key_store):
    """原子替换：旧 Key 被新 Key 顶掉，且不留下 mkstemp 临时文件。"""
    store = isolated_key_store
    store.module.save_api_key("sk-test-old-key-0001")
    store.module.save_api_key(FAKE_KEY)

    assert store.module.load_api_key() == FAKE_KEY, "第二次保存必须覆盖第一次"
    leftovers = sorted(p.name for p in store.file.parent.iterdir())
    assert leftovers == [store.file.name], \
        "原子写完成后目录里只该有最终密文，实际残留：%r" % (leftovers,)


@requires_windows
def test_corrupt_ciphertext_raises_actionable_error(isolated_key_store):
    """密文损坏时要给人话（提示可以删掉重存），不能把 WinError 直接抛给前端。"""
    store = isolated_key_store
    store.file.parent.mkdir(parents=True, exist_ok=True)
    store.file.write_bytes(b"not-a-dpapi-blob")

    with pytest.raises(RuntimeError, match="无法解密本机保存的 API Key"):
        store.module.load_api_key()
    assert store.module.api_key_configured() is False, "坏密文应按未配置处理"


def test_empty_ciphertext_file_is_reported(isolated_key_store):
    """空文件（例如写到一半断电）应明确报错，而不是当作"未配置"静默吞掉。"""
    store = isolated_key_store
    store.file.parent.mkdir(parents=True, exist_ok=True)
    store.file.write_bytes(b"")

    with pytest.raises(RuntimeError, match="文件为空"):
        store.module.load_api_key()
    assert store.module.api_key_configured() is False


@pytest.mark.parametrize("bad_value", [
    None,
    12345,
    "",
    "   ",
    "sk-短",
    "sk-test-" + "x" * 600,
    "sk-test-\x00abc",
])
def test_invalid_key_values_are_rejected_before_touching_disk(isolated_key_store,
                                                              bad_value):
    """非法输入必须在加密/落盘之前拒绝，避免留下半截文件或异常类型泄漏。"""
    store = isolated_key_store
    with pytest.raises(ValueError) as excinfo:
        store.module.save_api_key(bad_value)
    assert str(excinfo.value).startswith("API Key")
    assert not store.file.exists()


# ===========================================================================
# 3. 状态接口不泄露
# ===========================================================================
# 防的事故：设置页为了显示"已配置"把 Key 明文或密文一起返回；一旦如此，
# 浏览器的 devtools / 缓存 / 用户截图 / 报障贴图都会成为凭据泄露渠道。

@requires_windows
def test_status_reports_configured_without_returning_the_key(saved_key, server,
                                                              monkeypatch):
    _use_settings(monkeypatch, server, "https://api.deepseek.com",
                  model="deepseek-chat")
    status = server.api_settings_status("C:/fake-project")

    assert status == {"apiKeyConfigured": True,
                      "apiKeySource": "本机加密保存",
                      "model": "deepseek-chat"}
    assert set(status) == {"apiKeyConfigured", "apiKeySource", "model"}, \
        "状态接口只允许出现这三个字段，多一个字段就可能带出凭据"

    text = json.dumps(status, ensure_ascii=False)
    ciphertext = saved_key.file.read_bytes()
    assert FAKE_KEY not in text
    assert ciphertext.decode("latin-1") not in text
    assert ciphertext.hex() not in text


def test_status_reports_unconfigured_cleanly(isolated_key_store, summarize_mod,
                                             server, monkeypatch):
    """一条来源都没有时，状态是「未配置」而不是 None/异常。"""
    _use_settings(monkeypatch, server, "https://api.deepseek.com")
    status = server.api_settings_status("C:/fake-project")
    assert status == {"apiKeyConfigured": False,
                      "apiKeySource": "未配置",
                      "model": "deepseek-flash"}


def test_status_dotenv_source_does_not_leak_value(isolated_key_store,
                                                  summarize_mod, server,
                                                  monkeypatch):
    """回退到 .env 时只报告来源，绝不把 Key 值拼进来源说明。"""
    _use_settings(monkeypatch, server, "https://api.deepseek.com",
                  dotenv={"DEEPSEEK_API_KEY": DOTENV_KEY})
    status = server.api_settings_status("C:/fake-project")

    assert status["apiKeyConfigured"] is True
    assert status["apiKeySource"].startswith(".env 文件")
    assert DOTENV_KEY not in json.dumps(status, ensure_ascii=False)


# ===========================================================================
# 4. 来源优先级（UI 保存 > .env > 环境变量）
# ===========================================================================
# 防的事故：用户在界面上保存了新 Key，但整理/连接测试仍用旧 .env 里的 Key，
# 表现为"保存成功却认证失败"；或者 Web UI 注入子进程的 Key 被 .env 顶掉。

@requires_windows
def test_saved_ui_key_beats_dotenv_and_environment(saved_key, server, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", ENV_KEY)
    monkeypatch.setenv("CLASSNOTE_UI_API_KEY", CHILD_KEY)
    dotenv = {"DEEPSEEK_API_KEY": DOTENV_KEY}

    key, source = server._get_api_key("C:/fake-project", dotenv,
                                      "C:/fake-project/.env")
    assert (key, source) == (FAKE_KEY, "本机加密保存")


def test_child_injected_ui_key_beats_dotenv(isolated_key_store, summarize_mod,
                                            server, monkeypatch):
    """summarize 子进程里 UI Key 以 CLASSNOTE_UI_API_KEY 注入，必须压过旧 .env。"""
    monkeypatch.setenv("CLASSNOTE_UI_API_KEY", CHILD_KEY)
    monkeypatch.setenv("DEEPSEEK_API_KEY", ENV_KEY)

    key, source = server._get_api_key(
        "C:/fake-project", {"DEEPSEEK_API_KEY": DOTENV_KEY}, "C:/fake/.env")
    assert (key, source) == (CHILD_KEY, "Web UI 本机加密设置")


def test_dotenv_beats_environment_and_environment_is_last_resort(
        isolated_key_store, summarize_mod, server, monkeypatch):
    """没有 UI Key 时：.env > 环境变量；两者都没有则明确返回 (None, None)。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", ENV_KEY)
    root = "C:/fake-project"

    dotenv_key, dotenv_source = server._get_api_key(
        root, {"DEEPSEEK_API_KEY": DOTENV_KEY}, "C:/fake/.env")
    assert dotenv_key == DOTENV_KEY
    assert dotenv_source.startswith(".env 文件")

    env_key, env_source = server._get_api_key(root, {}, None)
    assert (env_key, env_source) == (ENV_KEY, "环境变量 DEEPSEEK_API_KEY")

    monkeypatch.delenv("DEEPSEEK_API_KEY")
    assert server._get_api_key(root, {}, None) == (None, None)


def test_cli_key_has_highest_priority_in_summarize(summarize_mod, monkeypatch):
    """命令行 --api-key 是最高优先级（手动覆盖一切配置的逃生门）。"""
    monkeypatch.setenv("CLASSNOTE_UI_API_KEY", CHILD_KEY)
    monkeypatch.setenv("DEEPSEEK_API_KEY", ENV_KEY)
    cli = "sk-cli-0123456789"

    result = summarize_mod.resolve_api_key(
        cli, {"DEEPSEEK_API_KEY": DOTENV_KEY}, "C:/fake/.env")
    assert result == (cli, "命令行参数")


# ===========================================================================
# 5. 子进程环境：只有「整理」子进程能拿到 Key
# ===========================================================================
# 防的事故：不管哪个步骤起的子进程都继承 CLASSNOTE_UI_API_KEY —— 转写脚本、
# ffmpeg 封装、被替换的第三方脚本都能顺手读到明文 Key；任务日志/崩溃报告
# 也可能把环境变量带出去。

@requires_windows
def test_child_env_injects_key_only_when_explicitly_allowed(saved_key,
                                                            tmp_path):
    import jobs

    root = tmp_path / "proj"
    root.mkdir()

    without = jobs._child_env(str(root), include_api_key=False)
    assert "CLASSNOTE_UI_API_KEY" not in without

    with_key = jobs._child_env(str(root), include_api_key=True)
    assert with_key["CLASSNOTE_UI_API_KEY"] == FAKE_KEY
    assert with_key["PYTHONIOENCODING"] == "utf-8"
    assert with_key["PYTHONUNBUFFERED"] == "1"
    assert with_key.get("PATH") == os.environ.get("PATH"), \
        "注入 Key 不能把子进程原本需要的环境变量弄丢"

    rootless = jobs._child_env(None, include_api_key=True)
    assert "CLASSNOTE_UI_API_KEY" not in rootless, \
        "没有项目根时不允许凭 include_api_key=True 就注入"


def test_child_env_does_not_decrypt_when_key_not_requested(isolated_key_store,
                                                           monkeypatch):
    """转写/预处理路径不仅"不带 Key"，甚至不该为它解密 DPAPI。"""
    import jobs

    calls = []

    def _boom():
        calls.append(1)
        raise AssertionError("不需要 Key 的子进程不应读取 DPAPI 密钥")

    monkeypatch.setattr(isolated_key_store.module, "load_api_key", _boom)

    env = jobs._child_env("C:/fake-project", include_api_key=False)
    assert calls == []
    assert "CLASSNOTE_UI_API_KEY" not in env

    jobs._child_env(None, include_api_key=True)   # root 为 None 时同样不读
    assert calls == []


@requires_windows
def test_only_summarize_step_receives_key_in_child_environment(
        saved_key, tmp_path, jobs_mod, monkeypatch):
    """端到端校验 jobs 的 label → include_api_key 路由：只有「整理」带 Key。"""
    root = tmp_path / "proj"
    root.mkdir()
    log = tmp_path / "task.log"
    record = {"_root": str(root), "_logAbs": str(log),
              "_cancel": threading.Event(), "_proc": None}

    captured = {}

    class _FakeProc:
        pid = 4242

        def wait(self, timeout=None):
            return 0

    def _fake_popen(cmd, **kwargs):
        captured[len(captured)] = {"cmd": cmd, "env": kwargs.get("env")}
        return _FakeProc()

    monkeypatch.setattr(jobs_mod.subprocess, "Popen", _fake_popen)

    # (label, 走哪个入口)：体检走 capture，其余走普通 _run_command。
    labels = [
        ("音频体检", jobs_mod._run_command_capture),
        ("音量归一化", jobs_mod._run_command),
        ("转写", jobs_mod._run_command),
        ("整理", jobs_mod._run_command),
    ]
    for label, runner in labels:
        runner(record, ["python.exe", "step.py"], 30, label)

    assert len(captured) == len(labels), "四次子进程启动都应被拦截观察"
    env_by_label = {label: captured[i]["env"] for i, (label, _runner)
                    in enumerate(labels)}

    assert env_by_label["整理"]["CLASSNOTE_UI_API_KEY"] == FAKE_KEY
    for label in ("转写", "音量归一化", "音频体检"):
        assert "CLASSNOTE_UI_API_KEY" not in env_by_label[label], \
            "%s 子进程不该拿到 API Key" % label

    log_text = log.read_text(encoding="utf-8")
    assert "$ python.exe step.py" in log_text, "命令本身仍应写进任务日志"
    assert "返回码 0" in log_text
    assert FAKE_KEY not in log_text, "Key 不允许出现在命令行或任务日志里"


# ===========================================================================
# 6. 「测试连接」的安全限制
# ===========================================================================
# 防的事故：连接测试把 Bearer Key 发到了错误的地方 —— 明文 HTTP（可被链路
# 中间人看到）、重定向后的第三方主机、本机代理或内网服务（SSRF）。

@pytest.mark.parametrize("base_url", [
    "http://api.deepseek.com",
    "http://127.0.0.1:8765",
])
def test_connection_requires_https(fake_deepseek_http, configured_key, server,
                                   monkeypatch, base_url):
    _use_settings(monkeypatch, server, base_url)

    with pytest.raises(ValueError, match="必须是 HTTPS 地址"):
        server.test_deepseek_connection("C:/fake-project")

    assert fake_deepseek_http["builds"] == []
    assert fake_deepseek_http["requests"] == [], \
        "协议校验失败时绝不能先发出请求（Key 会随请求头外发）"


@pytest.mark.parametrize("base_url", [
    "https://localhost",
    "https://LOCALHOST",
    "https://api.localhost",
    "https://printer.local",
    "https://127.0.0.1",
    "https://10.1.2.3",
    "https://172.16.5.4",
    "https://192.168.0.10",
    "https://169.254.169.254",
    "https://[::1]",
])
def test_connection_rejects_loopback_and_private_hosts(fake_deepseek_http,
                                                       configured_key, server,
                                                       monkeypatch, base_url):
    _use_settings(monkeypatch, server, base_url)

    with pytest.raises(ValueError, match="不接受"):
        server.test_deepseek_connection("C:/fake-project")

    assert fake_deepseek_http["requests"] == [], \
        "拒绝本机/私有地址时必须一个请求都不发"


@pytest.mark.parametrize("base_url", [
    "https://user:pw@api.deepseek.com",
    "https://api.deepseek.com?x=1",
    "https://api.deepseek.com#fragment",
])
def test_connection_rejects_credentials_query_and_fragment(
        fake_deepseek_http, configured_key, server, monkeypatch, base_url):
    """把凭据/参数/锚点塞进 base URL 会让最终请求地址不可预测，一律拒绝。"""
    _use_settings(monkeypatch, server, base_url)

    with pytest.raises(ValueError, match="必须是 HTTPS 地址"):
        server.test_deepseek_connection("C:/fake-project")

    assert fake_deepseek_http["requests"] == []


def test_connection_requires_key_before_building_request(isolated_key_store,
                                                         summarize_mod,
                                                         fake_deepseek_http,
                                                         server, monkeypatch):
    """没有任何来源的 Key 时直接提示配置，不创建请求。"""
    _use_settings(monkeypatch, server, "https://api.deepseek.com")

    with pytest.raises(ValueError, match="请先保存 API Key"):
        server.test_deepseek_connection("C:/fake-project")

    assert fake_deepseek_http["builds"] == []
    assert fake_deepseek_http["requests"] == []


def test_connection_calls_models_endpoint_with_bearer_and_no_redirect(
        fake_deepseek_http, configured_key, server, monkeypatch):
    """成功路径：只发 HTTPS GET /models，带 Bearer 头，且不安装默认重定向处理器。"""
    _use_settings(monkeypatch, server, "https://api.deepseek.com/",
                  model="deepseek-flash")

    result = server.test_deepseek_connection("C:/fake-project")

    assert result == {"authenticated": True,
                      "model": "deepseek-flash",
                      "modelAvailable": True,
                      "availableModels": ["deepseek-flash", "deepseek-chat"]}
    assert len(fake_deepseek_http["builds"]) == 1
    handlers = fake_deepseek_http["builds"][0]
    assert any(isinstance(h, server._NoRedirectHandler) for h in handlers), \
        "连接测试必须禁用重定向，否则 Bearer Key 会被带到重定向目标"

    assert len(fake_deepseek_http["requests"]) == 1
    request, timeout = fake_deepseek_http["requests"][0]
    headers = {k.lower(): v for k, v in request.header_items()}
    assert request.full_url == "https://api.deepseek.com/models"
    assert request.get_method() == "GET"
    assert headers["authorization"] == "Bearer " + FAKE_KEY
    assert headers["accept"] == "application/json"
    assert timeout == 20
    assert FAKE_KEY not in json.dumps(result), "返回值里不能带 Key"


def test_connection_reports_when_configured_model_is_missing(
        fake_deepseek_http, configured_key, server, monkeypatch):
    """只确认认证通过还不够，要明确告诉用户当前配置的模型是否可用。"""
    _use_settings(monkeypatch, server, "https://api.deepseek.com",
                  model="deepseek-not-in-list")
    fake_deepseek_http["payload"] = json.dumps(
        {"data": [{"id": "deepseek-chat"}]}).encode("utf-8")

    result = server.test_deepseek_connection("C:/fake-project")
    assert result["authenticated"] is True
    assert result["modelAvailable"] is False
    assert result["availableModels"] == ["deepseek-chat"]


def test_no_redirect_handler_refuses_to_rewrite_the_request(server):
    """重定向处理器本身必须明确拒绝""跟随"，这是不主动带 Key 换地址的根保证。"""
    handler = server._NoRedirectHandler()
    assert handler.redirect_request(
        None, None, 302, "Found", {}, "https://evil.example.com/steal") is None


def test_connection_turns_redirect_into_error_without_second_request(
        fake_deepseek_http, configured_key, server, monkeypatch):
    """真实 urllib 遇到 302 会变成 HTTPError；不能继续向新地址发第二个请求。"""
    _use_settings(monkeypatch, server, "https://api.deepseek.com")
    fake_deepseek_http["error"] = server.urllib.error.HTTPError(
        "https://api.deepseek.com/models", 302, "Found",
        {"Location": "https://evil.example.com/steal"}, None)

    with pytest.raises(RuntimeError, match="HTTP 302") as excinfo:
        server.test_deepseek_connection("C:/fake-project")

    assert len(fake_deepseek_http["requests"]) == 1, \
        "遇到重定向时不应再发第二个请求"
    assert "evil.example.com" not in str(excinfo.value)
    assert FAKE_KEY not in str(excinfo.value)


@pytest.mark.parametrize("code, message", [
    (401, "API Key 未通过认证"),
    (403, "账号没有访问模型列表的权限"),
    (429, "请求频率受限"),
])
def test_connection_maps_http_errors_without_leaking_key(
        fake_deepseek_http, configured_key, server, monkeypatch, code, message):
    """HTTP 错误要给可操作的中文说明，同时错误文本里不能出现 Key。"""
    _use_settings(monkeypatch, server, "https://api.deepseek.com")
    fake_deepseek_http["error"] = server.urllib.error.HTTPError(
        "https://api.deepseek.com/models", code, "err", {}, None)

    with pytest.raises(RuntimeError, match=message) as excinfo:
        server.test_deepseek_connection("C:/fake-project")
    assert ("HTTP %d" % code) in str(excinfo.value)
    assert FAKE_KEY not in str(excinfo.value)


# ===========================================================================
# 7. 非 Windows / DPAPI 不可用时的降级
# ===========================================================================
# 防的事故：在没有 DPAPI 的环境里（或用户配置目录缺失时）抛 AttributeError、
# 段错误，甚至半写一个文件；至少要把错误说人话，并让"是否已配置"能安全返回。

def test_non_windows_reports_controlled_runtime_error(isolated_key_store,
                                                      monkeypatch):
    import secrets_store

    monkeypatch.setattr(secrets_store, "os",
                        SimpleNamespace(name="posix", environ={}))
    monkeypatch.setattr(secrets_store, "_path", isolated_key_store.original_path)

    assert secrets_store.api_key_configured() is False

    for call in (lambda: secrets_store.save_api_key(FAKE_KEY),
                 secrets_store.load_api_key,
                 secrets_store.delete_api_key):
        with pytest.raises(RuntimeError, match="仅支持 Windows"):
            call()


def test_crypt_does_not_load_crypt32_on_non_windows(isolated_key_store,
                                                    monkeypatch):
    """非 Windows 必须在检查 os.name 后立刻失败，绝不尝试加载 crypt32。"""
    import secrets_store

    monkeypatch.setattr(secrets_store, "os",
                        SimpleNamespace(name="posix", environ={}))
    monkeypatch.setattr(
        secrets_store.ctypes, "WinDLL",
        lambda *args, **kwargs: pytest.fail("非 Windows 不应尝试加载 crypt32"))

    for protect in (True, False):
        with pytest.raises(RuntimeError, match="仅支持 Windows"):
            secrets_store._crypt(b"payload", protect)


@requires_windows
def test_default_path_is_under_localappdata(isolated_key_store):
    """默认密文位置是 README 承诺的 %LOCALAPPDATA%\\classnote\\（只拼路径不读写）。"""
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        pytest.skip("当前环境没有 LOCALAPPDATA")
    expected = os.path.join(base, "classnote", "deepseek-api-key.dpapi")
    assert isolated_key_store.original_path() == expected


@requires_windows
def test_missing_localappdata_is_reported(isolated_key_store, monkeypatch):
    """LOCALAPPDATA 环境变量缺失时也要给人话，而不是 KeyError/静默降级到别处。"""
    monkeypatch.setattr(isolated_key_store.module, "_path",
                        isolated_key_store.original_path)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    with pytest.raises(RuntimeError, match="LocalAppData"):
        isolated_key_store.module.load_api_key()


@requires_windows
def test_dpapi_load_failure_is_actionable(isolated_key_store, monkeypatch):
    """crypt32 不可用时，读取要转成"可删除后重存"的可操作错误。"""
    store = isolated_key_store
    store.file.parent.mkdir(parents=True, exist_ok=True)
    store.file.write_bytes(b"\x01\x00\x00\x00" + b"\x00" * 28)

    def _win_dll_unavailable(*args, **kwargs):
        raise OSError("模拟：crypt32 不可用")

    monkeypatch.setattr(store.module.ctypes, "WinDLL", _win_dll_unavailable)

    with pytest.raises(RuntimeError, match="无法解密本机保存的 API Key"):
        store.module.load_api_key()
    assert store.module.api_key_configured() is False


@requires_windows
def test_dpapi_save_failure_does_not_write_or_leak_secret(isolated_key_store,
                                                          monkeypatch):
    """加密失败时：抛受控异常、文件一个都不留、错误信息不含明文 Key。"""
    store = isolated_key_store

    def _win_dll_unavailable(*args, **kwargs):
        raise OSError("模拟：crypt32 不可用")

    monkeypatch.setattr(store.module.ctypes, "WinDLL", _win_dll_unavailable)

    with pytest.raises((OSError, RuntimeError)) as excinfo:
        store.module.save_api_key(FAKE_KEY)

    assert FAKE_KEY not in str(excinfo.value)
    assert not store.file.exists()
    assert not store.file.parent.exists(), "加密失败不应留下目录或临时文件"


# ===========================================================================
# 8. 设置接口：保存 / 删除 / 状态 / 连接测试（真实 HTTP，不联网）
# ===========================================================================
# 防的事故：接口层绕过上面所有保证 —— 比如没校验本地 token 就能改 Key、
# 保存时把 Key 拼进响应、状态接口顺手返回密文。

@requires_windows
def test_http_save_then_delete_key_roundtrip(live, isolated_key_store):
    store = isolated_key_store
    token = live["token"]

    status, body = raw_request(
        live["port"], "POST", "/api/settings/api-key",
        json_post_headers(live["port"], token=token),
        json.dumps({"apiKey": FAKE_KEY}).encode("utf-8"))
    assert status == 200
    assert json.loads(body) == {"saved": True}
    assert store.module.load_api_key() == FAKE_KEY
    assert store.file.is_file()

    status, body = raw_request(
        live["port"], "POST", "/api/settings/api-key/delete",
        json_post_headers(live["port"], token=token))
    assert status == 200
    assert json.loads(body) == {"deleted": True}
    assert not store.file.exists()
    assert store.module.load_api_key() is None

    status, body = raw_request(
        live["port"], "POST", "/api/settings/api-key/delete",
        json_post_headers(live["port"], token=token))
    assert status == 200
    assert json.loads(body) == {"deleted": False}


@requires_windows
def test_http_settings_endpoint_never_returns_key(saved_key, live, server,
                                                  monkeypatch):
    _use_settings(monkeypatch, server, "https://api.deepseek.com",
                  model="deepseek-chat")

    status, body = raw_request(live["port"], "GET", "/api/settings",
                               host_header(live["port"]))
    assert status == 200
    payload = json.loads(body.decode("utf-8"))
    assert payload == {"apiKeyConfigured": True,
                       "apiKeySource": "本机加密保存",
                       "model": "deepseek-chat"}

    ciphertext = saved_key.file.read_bytes()
    assert FAKE_KEY.encode("utf-8") not in body
    assert ciphertext not in body
    assert ciphertext.hex().encode("ascii") not in body


def test_http_save_without_token_has_no_side_effect(live, isolated_key_store):
    """没带本地 token 的写请求必须被拒，且不能落盘。"""
    status, body = raw_request(
        live["port"], "POST", "/api/settings/api-key",
        json_post_headers(live["port"]),          # 故意不带 token
        json.dumps({"apiKey": FAKE_KEY}).encode("utf-8"))

    assert status == 403
    assert "error" in json.loads(body.decode("utf-8"))
    assert not isolated_key_store.file.exists()
    assert isolated_key_store.module.load_api_key() is None


def test_http_wrong_token_is_rejected(live, isolated_key_store):
    status, _body = raw_request(
        live["port"], "POST", "/api/settings/api-key",
        json_post_headers(live["port"], token="wrong-token"),
        json.dumps({"apiKey": FAKE_KEY}).encode("utf-8"))

    assert status == 403
    assert not isolated_key_store.file.exists()


def test_http_delete_without_token_leaves_key_intact(live, isolated_key_store):
    """删除是破坏性操作：token 不对时文件必须原样保留（且服务不能崩）。"""
    store = isolated_key_store
    store.file.parent.mkdir(parents=True, exist_ok=True)
    store.file.write_bytes(b"dummy-ciphertext-not-a-real-key")

    status, _body = raw_request(
        live["port"], "POST", "/api/settings/api-key/delete",
        json_post_headers(live["port"]))

    assert status == 403
    assert store.file.is_file(), "未授权的删除请求不能真的删掉 Key"


def test_http_save_rejects_malformed_key_with_400(live, isolated_key_store):
    """非法 Key 是参数错误（400），不能变成 500 或静默保存。"""
    status, body = raw_request(
        live["port"], "POST", "/api/settings/api-key",
        json_post_headers(live["port"], token=live["token"]),
        json.dumps({"apiKey": "sk-短"}).encode("utf-8"))

    assert status == 400
    error = json.loads(body.decode("utf-8"))["error"]
    assert "API Key" in error
    assert not isolated_key_store.file.exists()


def test_http_connection_test_enforces_https_without_network(
        live, configured_key, fake_deepseek_http, server, monkeypatch):
    """HTTP 接口同样要过 HTTPS 校验，且校验失败时不能联网。"""
    _use_settings(monkeypatch, server, "http://api.deepseek.com")

    status, body = raw_request(
        live["port"], "POST", "/api/settings/test-connection",
        json_post_headers(live["port"], token=live["token"]))

    assert status == 400
    assert "HTTPS" in body.decode("utf-8")
    assert fake_deepseek_http["requests"] == []


@requires_windows
def test_http_save_when_dpapi_fails_returns_json_error_not_crash(
        live, isolated_key_store, summarize_mod, server, monkeypatch):
    """DPAPI 坏掉时接口要返回结构化错误、服务还活着，而不是连接被重置。"""
    store = isolated_key_store

    def _win_dll_unavailable(*args, **kwargs):
        raise OSError("模拟：crypt32 不可用")

    monkeypatch.setattr(store.module.ctypes, "WinDLL", _win_dll_unavailable)

    status, body = raw_request(
        live["port"], "POST", "/api/settings/api-key",
        json_post_headers(live["port"], token=live["token"]),
        json.dumps({"apiKey": FAKE_KEY}).encode("utf-8"))

    assert status == 500
    text = body.decode("utf-8")
    assert "error" in json.loads(text)
    assert FAKE_KEY not in text

    # 服务没崩：紧接着的状态接口仍能正常响应（此时没有任何可用 Key）。
    _use_settings(monkeypatch, server, "https://api.deepseek.com")
    status2, body2 = raw_request(live["port"], "GET", "/api/settings",
                                 host_header(live["port"]))
    assert status2 == 200
    assert json.loads(body2.decode("utf-8"))["apiKeyConfigured"] is False
