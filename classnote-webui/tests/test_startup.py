# -*- coding: utf-8 -*-
"""启动路径的回归测试（BUG-01）。

背景
----
`server.py` 的 `--open` 分支里，回调线程调用了 `time.sleep(0.6)`，
但模块顶部**没有 `import time`**。因为它在后台线程里执行，
异常会被线程静默吞掉（只打到 stderr），表现为
"双击快捷方式 → 窗口一闪 → 浏览器没开"，极难排查。

所以这里做两件事：
1. 把"延迟打开"抽成模块级函数，直接调用即可验证（不必派线程）；
2. 端到端地跑一遍 `main(["--open", ...])`，把 HTTP server、端口探测、
   浏览器打开全部 mock 掉，断言"确实发起了打开动作且没有异常"。

测试约束（任务书第 7 节）：不访问网络、不启动真实服务、不打开浏览器。
"""
import pytest


def test_open_browser_later_calls_open_url(server, monkeypatch):
    """延迟打开函数必须能正常跑完（缺 time 导入时这里会 NameError）。"""
    calls = []
    monkeypatch.setattr(server, "open_url", lambda url: calls.append(url) or True)

    # 关键：真的调用一次，而不是只检查模块里有没有 time
    result = server.open_browser_later("http://127.0.0.1:8799/", delay=0)

    assert result is True, "open_browser_later 应把 open_url 的返回值透传出来"
    assert calls == ["http://127.0.0.1:8799/"], "应当真的调用了 open_url"


def test_open_browser_later_handles_open_failure(server, monkeypatch):
    """浏览器打不开时不能抛异常（否则线程里又是一次静默失败）。"""
    monkeypatch.setattr(server, "open_url", lambda url: False)

    assert server.open_browser_later("http://127.0.0.1:8799/", delay=0) is False


def test_main_open_branch_opens_browser_without_error(
        server, monkeypatch, fake_project_root, sync_thread):
    """`--open` 启动分支端到端：mock 掉 httpserver 后应发起打开动作。"""
    opened = []

    monkeypatch.setattr(server, "_existing_instance", lambda host, port: False)
    monkeypatch.setattr(server, "_port_occupied", lambda host, port: False)

    class _FakeHTTPD:
        def __init__(self, addr, handler):
            self.addr = addr
            self.handler = handler

        def serve_forever(self):
            return None

        def server_close(self):
            return None

    monkeypatch.setattr(server, "ThreadingHTTPServer", _FakeHTTPD)
    monkeypatch.setattr(server, "open_browser_later",
                        lambda url, delay=0.6: opened.append(url) or True)

    code = server.main(["--root", str(fake_project_root), "--port", "8799",
                        "--open"])

    assert code == 0
    assert opened == ["http://127.0.0.1:8799/"], \
        "--open 分支应当把打开动作交给 open_browser_later"


def test_main_without_open_does_not_open_browser(
        server, monkeypatch, fake_project_root, sync_thread):
    """不加 --open 时不应有任何打开动作。"""
    opened = []

    monkeypatch.setattr(server, "_existing_instance", lambda host, port: False)
    monkeypatch.setattr(server, "_port_occupied", lambda host, port: False)

    class _FakeHTTPD:
        def __init__(self, addr, handler):
            pass

        def serve_forever(self):
            return None

        def server_close(self):
            return None

    monkeypatch.setattr(server, "ThreadingHTTPServer", _FakeHTTPD)
    monkeypatch.setattr(server, "open_browser_later",
                        lambda url, delay=0.6: opened.append(url) or True)

    code = server.main(["--root", str(fake_project_root), "--port", "8799"])

    assert code == 0
    assert opened == []


def test_main_rejects_missing_data_dir(server, tmp_path):
    """指向一个没有 data/ 的目录时应明确报错退出，而不是硬猜路径。"""
    code = server.main(["--root", str(tmp_path), "--port", "8799"])
    assert code == 1


# ---------------------------------------------------------------------------
# BUG-03：项目根目录的自动识别
# ---------------------------------------------------------------------------

def test_detect_root_sibling_layout(server, monkeypatch, tmp_path):
    """webui 与 classnote 平级时，应认出兄弟目录里的 classnote。"""
    webui = tmp_path / "classnote-webui"
    webui.mkdir()
    project = tmp_path / "classnote"
    (project / "data").mkdir(parents=True)

    monkeypatch.setattr(server, "HERE", str(webui))
    assert server._detect_default_root() == str(project)


def test_detect_root_integrated_layout(server, monkeypatch, tmp_path):
    """webui 作为项目子目录时（<项目>/webui/），上一级就是项目根。"""
    project = tmp_path / "classnote"
    webui = project / "webui"
    webui.mkdir(parents=True)
    (project / "data").mkdir()

    monkeypatch.setattr(server, "HERE", str(webui))
    assert server._detect_default_root() == str(project)


def test_detect_root_returns_none_when_ambiguous(server, monkeypatch, tmp_path):
    """什么都没有时返回 None —— 由调用方报错，不要硬编码个人路径。"""
    webui = tmp_path / "classnote-webui"
    webui.mkdir()

    monkeypatch.setattr(server, "HERE", str(webui))
    assert server._detect_default_root() is None


def test_detect_root_works_without_data_dir(server, monkeypatch, tmp_path):
    """**全新 clone 没有 data/**（个人数据被排除），也必须能认出项目根。

    这是公开仓库的实际场景：clone 下来第一次运行，data/ 还不存在。
    旧逻辑只认 data/，会直接报"找不到项目根"，只能手动 --root。
    """
    webui = tmp_path / "classnote-webui"
    webui.mkdir()
    project = tmp_path / "classnote"
    (project / "src").mkdir(parents=True)
    (project / "src" / "summarize.py").write_text("# 占位\n", encoding="utf-8")

    assert not (project / "data").exists(), "前提：这个场景下没有 data/"

    monkeypatch.setattr(server, "HERE", str(webui))
    assert server._detect_default_root() == str(project)


def test_detect_root_accepts_example_config_only(server, monkeypatch, tmp_path):
    """只有配置模板（courses.example.yaml）也算项目根。"""
    webui = tmp_path / "classnote-webui"
    webui.mkdir()
    project = tmp_path / "classnote"
    project.mkdir()
    (project / "courses.example.yaml").write_text("defaults: {}\n", encoding="utf-8")

    monkeypatch.setattr(server, "HERE", str(webui))
    assert server._detect_default_root() == str(project)


def test_main_without_root_and_no_layout_fails_clearly(server, monkeypatch, tmp_path):
    """识别不出项目根时应返回 1 并提示传 --root，而不是崩掉。"""
    webui = tmp_path / "classnote-webui"
    webui.mkdir()
    monkeypatch.setattr(server, "HERE", str(webui))
    monkeypatch.setattr(server, "_detect_default_root", lambda: None)

    assert server.main(["--port", "8799"]) == 1


def test_main_accepts_root_without_data_dir(server, monkeypatch, tmp_path):
    """**全新 clone 没有 data/ 也必须能启动。**

    回归：`main()` 曾经硬校验 `--root` 下有没有 `data/`，而公开仓库出于隐私
    不含 `data/`，导致"照 README 第一次启动就失败"。
    判据应和 `_detect_default_root()` 一致：看核心代码/配置，而不是个人数据。
    """
    root = tmp_path / "classnote"
    (root / "src").mkdir(parents=True)
    (root / "src" / "summarize.py").write_text("# 占位\n", encoding="utf-8")
    assert not (root / "data").exists(), "前提：这个场景没有 data/"

    class _FakeHTTPD:
        def __init__(self, addr, handler):
            self.addr = addr
            self.handler = handler

        def serve_forever(self):
            return None

        def server_close(self):
            return None

    monkeypatch.setattr(server, "_existing_instance", lambda h, p: False)
    monkeypatch.setattr(server, "_port_occupied", lambda h, p: False)
    monkeypatch.setattr(server, "ThreadingHTTPServer", _FakeHTTPD)
    monkeypatch.setattr(server, "open_browser_later", lambda *a, **k: True)

    jobs_mod = server._jobs()
    saved = (server.Handler.root, jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED)
    try:
        assert server.main(["--root", str(root), "--port", "8799"]) == 0
        assert server.Handler.root == str(root)
    finally:
        server.Handler.root, jobs_mod._STATE_ROOT, jobs_mod._STATE_LOADED = saved


def test_main_rejects_non_project_root(server, tmp_path):
    """空目录不是项目根：要明确报错退出，不能起一个空服务。"""
    empty = tmp_path / "empty"
    empty.mkdir()
    assert server.main(["--root", str(empty), "--port", "8799"]) == 1


# ---------------------------------------------------------------------------
# 只监听 loopback
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_host", [
    "0.0.0.0",
    "192.168.1.10",
    "10.0.0.5",
    "::",
    "example.com",
    "localhost.evil.com",
    "127.0.0.1.evil.com",
    "",
])
def test_non_loopback_host_is_rejected(server, bad_host):
    """除 127.0.0.1 / localhost 外都必须拒绝（含空串）。"""
    allowed, _ = server._check_loopback_host(bad_host)
    assert allowed is False


@pytest.mark.parametrize("good_host", ["127.0.0.1", "localhost", "  127.0.0.1  ",
                                       "LOCALHOST"])
def test_loopback_host_is_accepted(server, good_host):
    allowed, normalized = server._check_loopback_host(good_host)
    assert allowed is True
    assert normalized in ("127.0.0.1", "localhost")


def test_rejected_host_has_no_side_effects(server, monkeypatch, tmp_path):
    """被拒绝时不能创建 server、不能探测端口、不能开浏览器、不能注入 token。"""
    calls = []

    monkeypatch.setattr(server, "_detect_default_root", lambda: str(tmp_path))
    monkeypatch.setattr(server, "_existing_instance",
                        lambda h, p: calls.append("existing") or False)
    monkeypatch.setattr(server, "_port_occupied",
                        lambda h, p: calls.append("port") or False)
    monkeypatch.setattr(server, "open_browser_later",
                        lambda *a, **k: calls.append("browser"))

    class _Boom:
        def __init__(self, *a, **k):
            calls.append("server-created")
            raise AssertionError("不应该创建 HTTP server")

    monkeypatch.setattr(server, "ThreadingHTTPServer", _Boom)

    code = server.main(["--host", "0.0.0.0", "--port", "8799",
                        "--root", str(tmp_path)])

    assert code == 1, "非法 host 应返回非零"
    assert calls == [], "被拒绝时不该有任何副作用，实际发生：%r" % calls


def test_loopback_still_starts(server, monkeypatch, fake_project_root, sync_thread):
    """127.0.0.1 / localhost 仍能正常启动（不要因为加固把正常路径弄坏）。"""
    for host in ("127.0.0.1", "localhost"):
        captured = {}

        monkeypatch.setattr(server, "_existing_instance", lambda h, p: False)
        monkeypatch.setattr(server, "_port_occupied", lambda h, p: False)

        class _FakeHTTPD:
            def __init__(self, addr, handler):
                captured["addr"] = addr

            def serve_forever(self):
                return None

            def server_close(self):
                return None

        monkeypatch.setattr(server, "ThreadingHTTPServer", _FakeHTTPD)

        code = server.main(["--host", host, "--port", "8799",
                            "--root", str(fake_project_root)])
        assert code == 0, "合法 host %s 应该能启动" % host
        assert captured["addr"][0] == host
