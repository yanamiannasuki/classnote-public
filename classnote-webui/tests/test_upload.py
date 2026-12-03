# -*- coding: utf-8 -*-
"""音频上传接口的测试（DATA-01）。

要防的事故
----------
1. **内存爆掉**：旧实现按 Content-Length 一次性 `read()` 再写盘，
   两小时的录音几百 MB，多开几个任务就吃光内存。
2. **静默覆盖**：同名文件直接覆盖上一次的上传。
3. **半成品**：超限 / 中断后留下一个"看起来完整"的文件，被后续任务当真处理。
4. **改名混入**：只看扩展名的话，任意文件改名成 .m4a 就能进来。

测试在临时项目根里跑真实 HTTP 服务，不碰真实音频。
"""
import socket

import pytest

from http_helpers import host_header, raw_request, upload_headers

# 一个"文件头像 m4a"的最小字节串（只需前 8 字节有效）
FAKE_M4A = b"\x00\x00\x00\x20" + b"ftypM4A " + b"\x00" * 400
FAKE_MP3 = b"ID3\x03\x00\x00\x00" + b"\x00" * 400


def uploads_dir(live):
    return live["root"] / ".cache" / "uploads"


def list_uploads(live):
    d = uploads_dir(live)
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------

def test_valid_upload_succeeds(live):
    status, body = raw_request(
        live["port"], "POST", "/api/upload",
        upload_headers(live["port"], "lecture.m4a", live["token"]),
        FAKE_M4A)

    assert status == 201, body[:200]
    import json
    info = json.loads(body)
    assert info["bytes"] == len(FAKE_M4A)
    assert info["container"] == "mp4"
    assert (live["root"] / ".cache" / "uploads" / "lecture.m4a").is_file()


def test_mp3_upload_is_recognised(live):
    status, body = raw_request(
        live["port"], "POST", "/api/upload",
        upload_headers(live["port"], "a.mp3", live["token"]),
        FAKE_MP3)
    assert status == 201
    import json
    assert json.loads(body)["container"] == "mp3"


# ---------------------------------------------------------------------------
# 不覆盖：同名上传要换名字
# ---------------------------------------------------------------------------

def test_duplicate_filename_does_not_overwrite(live):
    first, _ = raw_request(
        live["port"], "POST", "/api/upload",
        upload_headers(live["port"], "same.m4a", live["token"]), FAKE_M4A)
    assert first == 201
    first_path = uploads_dir(live) / "same.m4a"
    first_bytes = first_path.read_bytes()

    second, body = raw_request(
        live["port"], "POST", "/api/upload",
        upload_headers(live["port"], "same.m4a", live["token"]), FAKE_MP3)
    assert second == 201

    import json
    second_path = live["root"] / ".cache" / "uploads" / \
        json.loads(body)["path"].split("uploads")[-1].lstrip("\\/")
    assert second_path != first_path, "同名上传必须换一个文件名"
    assert first_path.read_bytes() == first_bytes, "旧文件被覆盖了"
    assert len(list_uploads(live)) == 2


# ---------------------------------------------------------------------------
# 限额与非法长度
# ---------------------------------------------------------------------------

def test_oversized_declared_length_rejected(live, server, monkeypatch):
    monkeypatch.setattr(server, "MAX_UPLOAD_BYTES", 100)

    status, _ = raw_request(
        live["port"], "POST", "/api/upload",
        upload_headers(live["port"], "big.m4a", live["token"]),
        b"\x00" * 500)

    assert status == 413
    assert list_uploads(live) == [], "超限请求不该留下任何文件"


def test_non_numeric_content_length_rejected(live):
    headers = upload_headers(live["port"], "a.m4a", live["token"])
    headers["Content-Length"] = "abc"
    conn_status = _send_raw(live["port"], headers, b"")
    assert conn_status == 400
    assert list_uploads(live) == []


def test_negative_content_length_rejected(live):
    headers = upload_headers(live["port"], "a.m4a", live["token"])
    headers["Content-Length"] = "-5"
    assert _send_raw(live["port"], headers, b"") == 400
    assert list_uploads(live) == []


def test_missing_content_length_rejected(live):
    headers = upload_headers(live["port"], "a.m4a", live["token"])
    headers["Content-Length"] = "0"
    assert _send_raw(live["port"], headers, b"") == 400
    assert list_uploads(live) == []


def test_interrupted_upload_leaves_no_file(live):
    """声明 1000 字节但只发 10 字节就断开 → 必须报错且不留文件。"""
    headers = upload_headers(live["port"], "cut.m4a", live["token"])
    headers["Content-Length"] = "1000"

    sock = socket.create_connection(("127.0.0.1", live["port"]), timeout=10)
    try:
        lines = ["POST /api/upload HTTP/1.1"]
        lines += ["%s: %s" % (k, v) for k, v in headers.items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        sock.sendall(b"\x00" * 10)
    finally:
        sock.close()

    import time
    time.sleep(0.5)
    assert list_uploads(live) == [], "中断的上传不该留下半成品文件"


# ---------------------------------------------------------------------------
# 类型与内容校验
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("filename", ["a.txt", "a.exe", "a", "a.m4a.exe"])
def test_bad_extension_rejected(live, filename):
    status, _ = raw_request(
        live["port"], "POST", "/api/upload",
        upload_headers(live["port"], filename, live["token"]), FAKE_M4A)
    assert status == 400
    assert list_uploads(live) == []


def test_non_audio_content_rejected_even_with_audio_name(live):
    """改名混进来：扩展名是 .m4a，但内容不是音频。"""
    status, body = raw_request(
        live["port"], "POST", "/api/upload",
        upload_headers(live["port"], "fake.m4a", live["token"]),
        "这其实是纯文本，只是改了个名字。".encode("utf-8"))

    assert status == 400
    assert "音频" in body.decode("utf-8", "replace")
    assert list_uploads(live) == [], "被拒绝的文件必须删掉"


def test_missing_filename_rejected(live):
    headers = host_header(live["port"])
    headers["Content-Type"] = "application/octet-stream"
    headers["X-Classnote-Token"] = live["token"]
    status, _ = raw_request(live["port"], "POST", "/api/upload", headers,
                            FAKE_M4A)
    assert status == 400


def test_upload_requires_token(live):
    headers = upload_headers(live["port"], "a.m4a", "wrong-token")
    status, _ = raw_request(live["port"], "POST", "/api/upload", headers,
                            FAKE_M4A)
    assert status == 403
    assert list_uploads(live) == []


# ---------------------------------------------------------------------------
# 并发
# ---------------------------------------------------------------------------

def test_concurrent_uploads_get_distinct_paths(live):
    import threading

    results = []

    def worker(i):
        status, body = raw_request(
            live["port"], "POST", "/api/upload",
            upload_headers(live["port"], "same.m4a", live["token"]),
            FAKE_M4A + bytes([i]) * 8)
        results.append((status, body))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    statuses = [s for s, _ in results]
    assert statuses == [201] * 4, "并发上传应全部成功：%r" % statuses
    assert len(list_uploads(live)) == 4, "并发同名上传应各自落成不同文件"


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _send_raw(port, headers, body):
    """发送一个完全自定义的请求（用来构造畸形的 Content-Length）。"""
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        lines = ["POST /api/upload HTTP/1.1"]
        lines += ["%s: %s" % (k, v) for k, v in headers.items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        if body:
            sock.sendall(body)
        data = sock.recv(65536)
    finally:
        sock.close()
    head = data.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    parts = head.split()
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else -1
