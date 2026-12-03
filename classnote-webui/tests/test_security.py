# -*- coding: utf-8 -*-
"""本地 HTTP 服务的安全边界测试（SEC-01 ~ SEC-04）。

威胁模型
--------
服务只监听 127.0.0.1，但这**不等于**安全：

* 本机上的**恶意网页**可以往 127.0.0.1 发请求（CSRF）；
* DNS rebinding 可以让攻击者域名解析到 127.0.0.1，从而绕过"只监听本机"；
* `/api/process` 会真的跑 GPU 并产生**付费 API 调用**，被诱导一次就是真金白银；
* 笔记正文来自模型输出，属于**不可信输入**，渲染时必须清洗。

所以这里测的是：
    合法 Host 之外一律 403；写接口必须带本地 token；JSON 接口必须声明
    application/json；静态资源只暴露白名单；危险协议不能变成链接。

测试方式：在本机临时端口起一个真实 http.server（端口 0 让系统分配），
用 http.client 发请求。不访问外网、不启动 GPU、不调用付费 API。
"""
import json

import pytest

from http_helpers import host_header, json_post_headers, raw_request


# ---------------------------------------------------------------------------
# SEC-02：Host 校验（防 DNS rebinding）
# ---------------------------------------------------------------------------

def test_normal_host_is_accepted(live):
    """正常 Host 应能拿到课程列表。"""
    status, body = raw_request(live["port"], "GET", "/api/courses",
                           host_header(live["port"]))
    assert status == 200
    assert json.loads(body)["courses"] == []


@pytest.mark.parametrize("bad_host", [
    "evil.example.com",
    "evil.example.com:%(port)d",
    "127.0.0.1:%(port)d.evil.com",
    "localhost.evil.com:%(port)d",
])
def test_foreign_host_is_rejected(live, bad_host):
    """伪造 Host（DNS rebinding 的核心手法）必须被拒。"""
    status, body = raw_request(live["port"], "GET", "/api/courses",
                           {"Host": bad_host % {"port": live["port"]}})
    assert status == 403, "非法 Host 应返回 403，实际 %s: %r" % (status, body[:120])


def test_missing_host_is_rejected(live):
    """HTTP/1.1 缺 Host 属于畸形请求。"""
    status, _ = raw_request(live["port"], "GET", "/api/courses", {"Host": ""})
    assert status == 403


# ---------------------------------------------------------------------------
# SEC-02：本地 token（防 CSRF）
# ---------------------------------------------------------------------------

def _dummy_process_body():
    return json.dumps({"path": "inbox/x.m4a", "courseId": "demo"}).encode("utf-8")


def test_write_without_token_is_rejected(live, server):
    """没有 token 的写请求必须被拒 —— 且不能产生任何副作用（不建任务）。"""
    before = len(server._jobs().list_jobs(50))
    status, _ = raw_request(live["port"], "POST", "/api/process",
                        json_post_headers(live["port"]),
                        _dummy_process_body())
    assert status == 403
    after = len(server._jobs().list_jobs(50))
    assert after == before, "被拒绝的请求不应创建任务"


def test_write_with_wrong_token_is_rejected(live):
    status, _ = raw_request(live["port"], "POST", "/api/process",
                        json_post_headers(live["port"], token="wrong-token"),
                        _dummy_process_body())
    assert status == 403


def test_write_with_correct_token_passes_auth(live):
    """带对 token 后应通过鉴权（后续因参数不合法返回 4xx，但不能是 403）。"""
    status, body = raw_request(live["port"], "POST", "/api/process",
                           json_post_headers(live["port"], token=live["token"]),
                           json.dumps({"path": "", "courseId": ""}).encode())
    assert status != 403, "带了正确 token 不应再被 403：%r" % body[:120]
    assert status == 400, "空参数应返回 400"


def test_upload_requires_token(live):
    status, _ = raw_request(live["port"], "POST", "/api/upload",
                        {**host_header(live["port"]),
                         "X-Filename": "a.m4a",
                         "Content-Type": "application/octet-stream"},
                        b"x" * 64)
    assert status == 403


def test_cancel_requires_token(live):
    status, _ = raw_request(live["port"], "POST", "/api/jobs/nope/cancel",
                        json_post_headers(live["port"]))
    assert status == 403


def test_courses_create_requires_token(live, tmp_path):
    """未授权的新建课程不能落盘（不能生成目录 / 改 YAML）。"""
    status, _ = raw_request(live["port"], "POST", "/api/courses",
                        json_post_headers(live["port"]),
                        json.dumps({"id": "x", "name": "Y"}).encode())
    assert status == 403
    assert not (live["root"] / "data" / "Y").exists()


# ---------------------------------------------------------------------------
# SEC-02：Content-Type 与跨站来源
# ---------------------------------------------------------------------------

def test_json_endpoint_rejects_text_plain(live):
    """text/plain 属于"简单请求"，能绕过 CORS 预检 —— 必须拒绝。"""
    status, _ = raw_request(live["port"], "POST", "/api/process",
                        json_post_headers(live["port"], token=live["token"],
                                          ctype="text/plain"),
                        _dummy_process_body())
    assert status == 415


def test_cross_site_origin_is_rejected(live):
    status, _ = raw_request(live["port"], "POST", "/api/process",
                        json_post_headers(live["port"], token=live["token"],
                                          origin="http://evil.example.com"),
                        _dummy_process_body())
    assert status == 403


def test_same_origin_is_accepted(live):
    status, _ = raw_request(live["port"], "POST", "/api/process",
                        json_post_headers(
                            live["port"], token=live["token"],
                            origin="http://127.0.0.1:%d" % live["port"]),
                        json.dumps({"path": "", "courseId": ""}).encode())
    assert status == 400, "同源请求应通过 Origin 检查，只因参数空返回 400"


# ---------------------------------------------------------------------------
# SEC-03：静态资源白名单
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "/_server.out",
    "/_server.log",
    "/build_ppt.py",
    "/README.md",
    "/jobs.py",
    "/tests/conftest.py",
    "/__pycache__/server.cpython-314.pyc",
    "/ppt-app-full.png",
    "/logs/last-run.log",
    "/.env",
    "/../classnote/courses.yaml",
])
def test_private_files_are_not_served(live, path):
    status, body = raw_request(live["port"], "GET", path, host_header(live["port"]))
    assert status == 404, "%s 不应可读（实际 %s）" % (path, status)
    assert b"Traceback" not in body


def test_index_is_served(live):
    status, body = raw_request(live["port"], "GET", "/", host_header(live["port"]))
    assert status == 200
    assert b"classnote" in body


def test_index_embeds_token_but_never_leaks_placeholder(live):
    """页面里注入 token 供前端使用，但模板占位符本身不能留在响应里。"""
    status, body = raw_request(live["port"], "GET", "/", host_header(live["port"]))
    assert status == 200
    text = body.decode("utf-8", "replace")
    assert "__CLASSNOTE_TOKEN__" not in text, "占位符没被替换，前端会拿不到 token"
    assert live["token"] in text


# ---------------------------------------------------------------------------
# SEC-01：剪贴板不得经过 shell
# ---------------------------------------------------------------------------

def test_copy_to_clipboard_does_not_use_shell(server, monkeypatch):
    """待复制文本不能被当作 shell 命令解释。"""
    called = {}

    def fake_run(args, **kwargs):
        called["args"] = args
        called["kwargs"] = kwargs

        class _R:
            returncode = 0
            stdout = b""
            stderr = b""
        return _R()

    monkeypatch.setattr(server.subprocess, "run", fake_run)

    evil = 'x" & del /f /q C:\\ & echo "'
    server.copy_to_clipboard(evil)

    assert "args" in called, "应当调用了 subprocess.run"
    args = called["args"]
    assert isinstance(args, (list, tuple)), \
        "必须用参数数组，不能是拼接出来的命令字符串（拿到的是 %r）" % (args,)
    assert called["kwargs"].get("shell", False) is False, "禁止 shell=True"


def test_open_browser_endpoint_is_gone(live):
    """SEC-01 要求移除这个接口：它有副作用，且曾用 Host 拼 URL。"""
    status, _ = raw_request(live["port"], "GET", "/api/open-browser",
                        host_header(live["port"]))
    assert status == 404, "/api/open-browser 应当已被移除"
