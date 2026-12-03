# -*- coding: utf-8 -*-
"""pytest 共享夹具（classnote-webui）。

Web UI 这一层原本没有任何测试，这是第一份脚手架。

依赖关系
--------
* `server.py` / `jobs.py` 位于本目录（webui 根），直接加进 sys.path 即可导入；
* 它们会 `import` 核心流水线的模块（`summarize` 等），那些在
  `../classnote/src` 下，所以也要加进 sys.path。

注意：本文件只做路径准备，**不启动服务器、不访问网络、不调用 GPU 和付费 API**。
"""
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
WEBUI = TESTS_DIR.parent                       # classnote-webui/
CLASSNOTE = WEBUI.parent / "classnote"         # 兄弟目录
SRC = CLASSNOTE / "src"

for p in (WEBUI, SRC):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


@pytest.fixture
def server():
    """导入 server 模块（不会启动任何服务）。"""
    import server as mod
    return mod


@pytest.fixture
def fake_project_root(tmp_path):
    """一个最小的项目根：只需要有 data/ 目录就能通过 server.main() 的前置校验。"""
    root = tmp_path / "classnote"
    (root / "data").mkdir(parents=True)
    return root


@pytest.fixture
def sync_thread(monkeypatch):
    """把 threading.Thread 换成"start() 就在当前线程同步执行"的替身。

    这样 main() 里"起个线程去开浏览器"的行为可以被确定性地断言，
    不必 sleep 去赌线程调度，也不会真的启动浏览器。
    """
    class _SyncThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None, **kw):
            self._target = target
            self._args = args
            self._kwargs = kwargs or {}

        def start(self):
            if self._target is not None:
                self._target(*self._args, **self._kwargs)

        def join(self, timeout=None):
            return None

    import threading
    monkeypatch.setattr(threading, "Thread", _SyncThread)
    return _SyncThread


# ---------------------------------------------------------------------------
# 真实 HTTP 服务夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def live(server, tmp_path):
    """在一个临时端口上起真实服务，返回地址和 token。

    用完自动关闭。**不访问外网、不启动 GPU、不调用付费 API。**
    """
    import threading

    root = tmp_path / "classnote"
    (root / "data").mkdir(parents=True)
    (root / "prompts" / "courses").mkdir(parents=True)

    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]

    token = "unit-test-token-not-secret"

    # ★ Handler 的这几个属性是**类级全局状态**。测试之间不还原的话，
    #   后面用 Handler 的测试会继承上一个测试的 root/token/hosts ——
    #   "单跑绿、全套红" 往往就是这种跨文件残留造成的。所以先存后还原。
    saved_handler = (server.Handler.root, server.Handler.token,
                     server.Handler.allowed_hosts)

    server.Handler.root = str(root)
    server.Handler.token = token
    server.Handler.allowed_hosts = {
        "127.0.0.1:%d" % port,
        "localhost:%d" % port,
    }

    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        yield {"port": port, "token": token, "root": root}
    finally:
        httpd.shutdown()
        httpd.server_close()
        (server.Handler.root, server.Handler.token,
         server.Handler.allowed_hosts) = saved_handler
