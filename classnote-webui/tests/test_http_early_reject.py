# -*- coding: utf-8 -*-
"""「早拒」请求（还没读 body 就回 4xx）的稳定性回归。

背景（2026-12-15 实测 flaky）：
  `test_upload` 的"坏扩展名"与 `test_security` 的"跨站 Origin"在 CPU 被转写占满时
  偶发 `ConnectionAbortedError / WinError 10053`（RST）：服务端在读完请求体之前
  就回 4xx 并关闭连接，Windows 客户端正写着/还没读到响应时就会吃到 RST。

修复（server.py）：
  do_POST 开头记录未读 Content-Length → `_send()` 前 `_drain_pending_body()`
  丢弃未读的少量 body（上限 64 KiB）；请求体已读完的位置（JSON 分支、上传开始）
  把标记清空。这样早拒的 400/403/415 响应能完整到达客户端。

本文件：
  1. 直接单测 `_drain_pending_body` 的读取量/上限/空操作；
  2. 用 32 KiB 请求体对四类早拒接口各重复 6 次，必须都拿到合法 JSON 错误。
"""
import io
import json
from pathlib import Path

from http_helpers import json_post_headers, raw_request, upload_headers

BIG = 32 * 1024


class _FakeHandler:
    """只带 `_body_pending` / `rfile` 的最小替身，用来单测 drain 逻辑。"""

    def __init__(self, pending, data=b""):
        self._body_pending = pending
        self.rfile = io.BytesIO(data)


def test_drain_reads_only_declared_bytes(server):
    h = _FakeHandler(10, b"0123456789REST")
    server.Handler._drain_pending_body(h)
    assert h._body_pending is None
    assert h.rfile.read() == b"REST"


def test_drain_caps_huge_body(server):
    h = _FakeHandler(200000, b"x" * 200000)
    server.Handler._drain_pending_body(h)
    assert h._body_pending is None
    # 只读掉 64 KiB 上限，剩余不陪超大 body 读完
    assert len(h.rfile.read()) == 200000 - 64 * 1024


def test_drain_noop_without_pending(server):
    h = _FakeHandler(None, b"never read")
    server.Handler._drain_pending_body(h)
    assert h.rfile.read() == b"never read"


def _assert_json_error(status, body, code):
    assert status == code, (status, body[:200])
    payload = json.loads(body.decode("utf-8"))
    assert "error" in payload


def test_bad_upload_extension_with_body_gets_json(live):
    big = b"\x00" * BIG
    for i in range(6):
        status, body = raw_request(
            live["port"], "POST", "/api/upload",
            upload_headers(live["port"], "bad-%d.exe" % i, live["token"]), big)
        _assert_json_error(status, body, 400)
    up = Path(live["root"]) / ".cache" / "uploads"
    assert not (up.is_dir() and any(up.glob("*"))), "被拒的上传不该留下文件"


def test_cross_site_origin_with_body_gets_json(live):
    big = b'{"path":"x","courseId":"demo"}' + b" " * BIG
    for _ in range(6):
        status, body = raw_request(
            live["port"], "POST", "/api/process",
            json_post_headers(live["port"], token=live["token"],
                              origin="http://evil.example.com"), big)
        _assert_json_error(status, body, 403)


def test_wrong_token_with_body_gets_json(live):
    big = b'{"path":"x","courseId":"demo"}' + b" " * BIG
    for _ in range(6):
        status, body = raw_request(
            live["port"], "POST", "/api/process",
            json_post_headers(live["port"], token="wrong-token"), big)
        _assert_json_error(status, body, 403)


def test_non_json_content_type_with_body_gets_json(live):
    big = b'{"path":"x","courseId":"demo"}' + b" " * BIG
    for _ in range(6):
        status, body = raw_request(
            live["port"], "POST", "/api/process",
            json_post_headers(live["port"], token=live["token"], ctype="text/plain"), big)
        _assert_json_error(status, body, 415)


def test_bad_content_length_with_body_does_not_crash(live):
    headers = json_post_headers(live["port"], token=live["token"])
    headers["Content-Length"] = "abc"
    status, body = raw_request(live["port"], "POST", "/api/process", headers, b"")
    _assert_json_error(status, body, 400)
