# -*- coding: utf-8 -*-
"""P1 v6 实测三项修复回归测试（2026-12-31）。

覆盖：
* 入队前校验 API Key 连通性与模型可用性（/api/process、/api/standalone AI 总结）；
* 纯转写离线可用，绝不调用 test_deepseek_connection；
* 停止本地服务后的「已停止」提示视图与尝试 window.close()；
* 前端提交前「正在校验 API Key 与连接…」提示与可重试错误展示。
"""
import json
from pathlib import Path

import pytest

from http_helpers import json_body, json_post_headers, raw_request

WEBUI = Path(__file__).resolve().parent.parent
HTML = (WEBUI / "index.html").read_text(encoding="utf-8")


def _make_upload(root, name):
    upload_dir = root / ".cache" / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    audio = upload_dir / name
    audio.write_bytes(b"fake-audio")
    return audio


@pytest.mark.parametrize("failure", [
    RuntimeError("API Key 未通过认证（HTTP 401）"),
    RuntimeError("无法连接 DeepSeek API：timed out"),
    ValueError("DeepSeek API 地址必须是 HTTPS 地址"),
    ValueError("请先保存 API Key，或配置 .env / DEEPSEEK_API_KEY"),
])
def test_process_connection_failure_rejected_before_enqueue(live, server, monkeypatch, failure):
    """Key 已保存但连接测试失败时，课程任务返回 400 且不入队。"""
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: ("sk-invalid", "测试"))

    def _boom(*args, **kwargs):
        raise failure

    monkeypatch.setattr(server, "test_deepseek_connection", _boom)
    calls = []
    monkeypatch.setattr(server._jobs(), "submit",
                        lambda *a, **k: calls.append((a, k)) or "job-should-not-exist")

    status, body = raw_request(
        live["port"], "POST", "/api/process",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path="inbox/x.m4a", courseId="demo"))
    assert status == 400, body
    data = json.loads(body)
    assert "DeepSeek API Key 无效或连接测试失败" in data["error"]
    assert str(failure) in data["error"]
    assert "AI 与 API 设置" in data["error"]
    assert "sk-invalid" not in data["error"]
    assert calls == []


def test_process_model_unavailable_rejected_before_enqueue(live, server, monkeypatch):
    """连接测试通过但配置模型不在可用列表时，返回 400 且不入队。"""
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: ("sk-test", "测试"))
    monkeypatch.setattr(server, "test_deepseek_connection",
                        lambda *a, **k: {"authenticated": True, "model": "deepseek-chat-v9",
                                         "modelAvailable": False})
    calls = []
    monkeypatch.setattr(server._jobs(), "submit",
                        lambda *a, **k: calls.append((a, k)) or "job-should-not-exist")

    status, body = raw_request(
        live["port"], "POST", "/api/process",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path="inbox/x.m4a", courseId="demo"))
    assert status == 400, body
    data = json.loads(body)
    assert "模型不可用" in data["error"]
    assert "deepseek-chat-v9" in data["error"]
    assert calls == []


@pytest.mark.parametrize("failure", [
    RuntimeError("API Key 未通过认证（HTTP 401）"),
    RuntimeError("无法连接 DeepSeek API：timed out"),
    ValueError("DeepSeek API 地址必须是 HTTPS 地址"),
])
def test_standalone_connection_failure_rejected_and_upload_cleaned(
        live, server, monkeypatch, failure):
    """AI 总结模式连接测试失败时返回 400、清理上传暂存文件且不入队。"""
    audio = _make_upload(Path(live["root"]), "needs-connection.m4a")
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: ("sk-invalid", "测试"))

    def _boom(*args, **kwargs):
        raise failure

    monkeypatch.setattr(server, "test_deepseek_connection", _boom)
    calls = []
    monkeypatch.setattr(server._jobs(), "submit_standalone",
                        lambda *a, **k: calls.append((a, k)) or "job-should-not-exist")

    status, body = raw_request(
        live["port"], "POST", "/api/standalone",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path=str(audio), language="zh", aiSummary=True))
    assert status == 400, body
    data = json.loads(body)
    assert "DeepSeek API Key 无效或连接测试失败" in data["error"]
    assert "（或关闭「AI 总结」后仅转写）" in data["error"]
    assert "sk-invalid" not in data["error"]
    assert not audio.exists(), "被拒后应清理上传暂存文件"
    assert calls == []


def test_standalone_model_unavailable_rejected_and_upload_cleaned(live, server, monkeypatch):
    """AI 总结模式模型不可用时返回 400，并清理上传暂存文件、不入队。"""
    audio = _make_upload(Path(live["root"]), "model-unavailable.m4a")
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: ("sk-test", "测试"))
    monkeypatch.setattr(server, "test_deepseek_connection",
                        lambda *a, **k: {"authenticated": True, "model": "deepseek-chat-v9",
                                         "modelAvailable": False})
    calls = []
    monkeypatch.setattr(server._jobs(), "submit_standalone",
                        lambda *a, **k: calls.append((a, k)) or "job-should-not-exist")

    status, body = raw_request(
        live["port"], "POST", "/api/standalone",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path=str(audio), language="zh", aiSummary=True))
    assert status == 400, body
    data = json.loads(body)
    assert "模型不可用" in data["error"]
    assert "（或关闭「AI 总结」后仅转写）" in data["error"]
    assert not audio.exists()
    assert calls == []


def test_standalone_offline_never_calls_connection_test(live, server, monkeypatch):
    """纯转写（aiSummary=false）完全离线可用，绝不调用 test_deepseek_connection。"""
    audio = _make_upload(Path(live["root"]), "offline-only.m4a")
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: (None, None))
    conn_calls = []

    def _boom(*args, **kwargs):
        conn_calls.append((args, kwargs))
        raise AssertionError("纯转写不应调用连接测试")

    monkeypatch.setattr(server, "test_deepseek_connection", _boom)
    calls = []
    monkeypatch.setattr(server._jobs(), "submit_standalone",
                        lambda *a, **k: calls.append((a, k)) or "job-offline")

    status, body = raw_request(
        live["port"], "POST", "/api/standalone",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path=str(audio), language="zh", aiSummary=False))
    assert status == 202, body
    assert json.loads(body)["id"] == "job-offline"
    assert len(calls) == 1
    assert conn_calls == []


# ---------------------------------------------------------------------------
# 前端静态检查
# ---------------------------------------------------------------------------

def test_stopped_view_and_window_close():
    assert 'id="serviceStoppedView"' in HTML
    assert "Classnote 本地服务已停止" in HTML
    assert ("服务已停止，可以安全关闭此页面；如需再次使用，请通过桌面快捷方式或启动脚本重新打开。"
            "如果浏览器未自动关闭，请直接关闭此标签页。") in HTML
    assert "function showServiceStoppedView()" in HTML
    assert "showServiceStoppedView();" in HTML
    assert "try{window.close();}catch(e){}" in HTML
    assert "setTimeout(" in HTML
    # 成功分支才切换到已停止视图，失败时保留按钮可重试
    stopped_fn = HTML.index("function showServiceStoppedView()")
    stop_fn = HTML.index("async function stopLocalService()")
    assert stop_fn < stopped_fn


def test_submit_preflight_hint_and_retryable_errors():
    start_proc = HTML[HTML.index("async function startProcess()"):HTML.index("async function uploadFile(")]
    start_standalone = HTML[HTML.index("async function startStandalone()"):HTML.index("async function standaloneAction(")]
    assert "正在校验 API Key 与连接…" in start_proc
    assert "正在校验 API Key 与连接…" in start_standalone
    assert "fetch('/api/process'" in start_proc
    assert "fetch('/api/standalone'" in start_standalone
    assert "$('jobBox').innerHTML = '<p class=\"err\">'+esc(e.message)+'</p>';" in start_proc
    assert "status.innerHTML='<p class=\"err\">'+esc(e.message)+'</p>';" in start_standalone
    assert "btn.disabled = false;" in start_proc
    assert "btn.disabled=false;" in start_standalone
