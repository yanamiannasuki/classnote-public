# -*- coding: utf-8 -*-
"""P1 UX 修复回归测试（2026-12-31）。

覆盖：
* `/api/process`、`/api/standalone`（仅 AI 总结）缺 API Key 时在入队前返回 400；
* 处理新录音视图「+ 新建课程」入口与弹窗字段；
* API 测试连接状态位置、红/绿/琥珀样式；
* 处理新录音底部设备文案动态化；
* 便携版右上角「停止本地服务」按钮（默认隐藏、二次确认、复用停止接口）。
"""
import json
import re
from pathlib import Path

from http_helpers import json_body, json_post_headers, raw_request

WEBUI = Path(__file__).resolve().parent.parent
HTML = (WEBUI / "index.html").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 后端：缺 API Key 前置检测
# ---------------------------------------------------------------------------

def test_process_missing_key_rejected_before_enqueue(live, server, monkeypatch):
    """缺 Key 的课程任务必须返回 400，且不能调用 jobs.submit 入队。"""
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: (None, None))
    jobs_mod = server._jobs()
    calls = []
    monkeypatch.setattr(jobs_mod, "submit",
                        lambda *a, **k: calls.append((a, k)) or "job-should-not-exist")

    status, body = raw_request(
        live["port"], "POST", "/api/process",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path="inbox/x.m4a", courseId="demo"))
    assert status == 400, body
    data = json.loads(body)
    assert "API Key" in data["error"]
    assert calls == [], "缺 Key 时不应该创建任务"


def test_standalone_missing_key_rejected_and_upload_cleaned(live, server, monkeypatch):
    """AI 总结模式缺 Key 返回 400，并清理上传的暂存文件、不入队。"""
    root = Path(live["root"])
    upload_dir = root / ".cache" / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    audio = upload_dir / "needs-key.m4a"
    audio.write_bytes(b"fake-audio")

    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: (None, None))
    jobs_mod = server._jobs()
    calls = []
    monkeypatch.setattr(jobs_mod, "submit_standalone",
                        lambda *a, **k: calls.append((a, k)) or "job-should-not-exist")

    status, body = raw_request(
        live["port"], "POST", "/api/standalone",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path=str(audio), language="zh", aiSummary=True))
    assert status == 400, body
    assert "API Key" in json.loads(body)["error"]
    assert not audio.exists(), "缺 Key 被拒后应清理上传暂存文件"
    assert calls == []


def test_standalone_without_ai_summary_works_without_key(live, server, monkeypatch):
    """纯转写（aiSummary=false）不依赖 API Key，缺 Key 仍应正常放行。"""
    root = Path(live["root"])
    upload_dir = root / ".cache" / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    audio = upload_dir / "offline.m4a"
    audio.write_bytes(b"fake-audio")

    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: (None, None))
    jobs_mod = server._jobs()
    calls = []
    monkeypatch.setattr(jobs_mod, "submit_standalone",
                        lambda *a, **k: calls.append((a, k)) or "job-offline")

    status, body = raw_request(
        live["port"], "POST", "/api/standalone",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path=str(audio), language="zh", aiSummary=False))
    assert status == 202, body
    assert json.loads(body)["id"] == "job-offline"
    assert len(calls) == 1
    assert calls[0][1]["ai_summary"] is False


def test_process_with_key_still_enqueues(live, server, monkeypatch):
    """配置了 Key 的课程任务仍然正常入队。"""
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: ("sk-test", "测试"))
    monkeypatch.setattr(server, "test_deepseek_connection",
                        lambda *a, **k: {"authenticated": True, "modelAvailable": True})
    jobs_mod = server._jobs()
    calls = []
    monkeypatch.setattr(jobs_mod, "submit",
                        lambda *a, **k: calls.append((a, k)) or "job-ok")

    status, body = raw_request(
        live["port"], "POST", "/api/process",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path="inbox/x.m4a", courseId="demo"))
    assert status == 202, body
    assert json.loads(body)["id"] == "job-ok"
    assert len(calls) == 1


def test_standalone_ai_summary_with_key_enqueues(live, server, monkeypatch):
    """配置了 Key 时，AI 总结模式的单录音任务正常入队。"""
    root = Path(live["root"])
    upload_dir = root / ".cache" / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    audio = upload_dir / "with-key.m4a"
    audio.write_bytes(b"fake-audio")
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: ("sk-test", "测试"))
    monkeypatch.setattr(server, "test_deepseek_connection",
                        lambda *a, **k: {"authenticated": True, "modelAvailable": True})
    jobs_mod = server._jobs()
    calls = []
    monkeypatch.setattr(jobs_mod, "submit_standalone",
                        lambda *a, **k: calls.append((a, k)) or "job-ai-ok")

    status, body = raw_request(
        live["port"], "POST", "/api/standalone",
        json_post_headers(live["port"], token=live["token"]),
        json_body(path=str(audio), language="zh", aiSummary=True))
    assert status == 202, body
    assert json.loads(body)["id"] == "job-ai-ok"
    assert len(calls) == 1
    assert calls[0][1]["ai_summary"] is True


# ---------------------------------------------------------------------------
# 前端静态检查
# ---------------------------------------------------------------------------

def _view(view_id):
    m = re.search(r'<section class="view" id="view-%s"([^>]*)>(.*?)</section>'
                  % re.escape(view_id), HTML, re.S)
    assert m, "找不到 %s 视图" % view_id
    return m.group(2)


def test_process_new_course_entry_and_dialog_fields():
    proc = _view("process")
    assert 'id="processNewCourseBtn"' in proc
    assert "+ 新建课程" in proc
    assert 'id="processNewCourseDialog"' in proc
    for field in ('pcId', 'pcName', 'pcDir', 'pcLang', 'pcCategory'):
        assert 'id="%s"' % field in proc, "新建课程弹窗缺字段 %s" % field
    # 创建成功后调用现有接口并自动选中新课程
    assert "function openProcessNewCourse()" in HTML
    assert "async function createCourseFromProcess()" in HTML
    assert "fetch('/api/courses'" in HTML
    assert "await refreshCourses();" in HTML
    assert "$('courseSel').value=d.id;" in HTML


def test_api_test_status_moved_below_delete_key_and_styled():
    box = re.search(r'<details class="newcourse" id="apiSettingsBox">(.*?)</details>',
                    HTML, re.S).group(1)
    delete_pos = box.index('id="deleteApiKeyBtn"')
    status_pos = box.index('id="apiTestStatus"')
    note_pos = box.index('class="api-setting-note"')
    assert delete_pos < status_pos < note_pos, \
        "#apiTestStatus 应位于删除 Key 按钮正下方、灰色说明文字上方"
    assert box.count('id="apiTestStatus"') == 1
    for cls in ('.api-test-status.ok', '.api-test-status.warn', '.api-test-status.err'):
        assert cls in HTML, "缺少测试连接状态样式 %s" % cls
    assert "setApiTestStatus('认证通过，模型 '+d.model+' 可用" in HTML
    assert ",'ok');" in HTML
    assert ",'warn');" in HTML
    assert ",'err');" in HTML


def test_process_note_device_text_is_dynamic():
    assert "GPU 转写和一次 API 整理" not in HTML, "不应再写死 GPU 转写"
    assert 'id="processDeviceNote"' in HTML
    assert "function processDeviceLabel()" in HTML
    assert "state.runtime && state.runtime.configuredDevice" in HTML
    assert "'本地 CPU 转写'" in HTML
    assert "'本地 GPU 转写'" in HTML
    assert "'本地转写'" in HTML
    assert "updateProcessNote();" in HTML


def test_top_right_stop_button_for_portable_only():
    # 按钮在页面右上角、默认 hidden，非便携模式不显示
    m = re.search(r'<button[^>]*id="stopPortableTop"[^>]*>', HTML)
    assert m, "缺少右上角停止按钮 #stopPortableTop"
    assert "hidden" in m.group(0)
    assert "#stopPortableTop{" in HTML and "position:fixed;" in HTML
    assert "right:18px;" in HTML
    # 便携模式初始化时才显示
    assert "$('stopPortableTop').hidden=false;" in HTML
    # 复用同一处理函数，点击前有明确二次确认
    assert "function stopLocalService()" in HTML
    assert "$('stopPortableTop').onclick=stopLocalService;" in HTML
    assert "$('stopPortable').onclick=stopLocalService;" in HTML
    assert "确定要停止本地服务吗？若有进行中的转写/整理任务将被中断；停止后可从桌面快捷方式或启动脚本重新打开。" in HTML
    assert "fetch('/api/portable/stop'" in HTML
