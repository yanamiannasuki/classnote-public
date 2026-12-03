# -*- coding: utf-8 -*-
"""HTTP 测试用的小工具（不是 fixture，直接 import 使用）。

放在独立模块里而不是 conftest，是因为它们需要在多个测试文件里被当作
普通函数调用 —— conftest 里定义的普通函数不会自动对其他文件可见。
"""
import http.client
import json


def raw_request(port, method, path, headers=None, body=b"", timeout=10):
    """发一个原始请求，允许完全自定义 Host 等请求头。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        if body:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body:
            conn.send(body)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, data
    finally:
        conn.close()


def host_header(port):
    """构造一个合法的 Host 头。"""
    return {"Host": "127.0.0.1:%d" % port}


def json_post_headers(port, token=None, origin=None, ctype="application/json"):
    """写接口的请求头：Host + Content-Type（+ 可选 token / Origin）。"""
    h = host_header(port)
    h["Content-Type"] = ctype
    if token is not None:
        h["X-Classnote-Token"] = token
    if origin is not None:
        h["Origin"] = origin
    return h


def upload_headers(port, filename, token):
    """上传接口的请求头（body 是原始字节，文件名走自定义头）。"""
    h = host_header(port)
    h["Content-Type"] = "application/octet-stream"
    h["X-Classnote-Token"] = token
    h["X-Filename"] = filename
    return h


def json_body(**kwargs):
    return json.dumps(kwargs).encode("utf-8")
