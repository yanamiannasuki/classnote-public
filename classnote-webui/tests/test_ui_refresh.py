# -*- coding: utf-8 -*-
"""v0.1.0 UI 易用性与美观度重构静态回归测试。

确保纸面风与所有既有 DOM ID、接口、安全机制、引导、停止按钮与测试连接
状态语义完整保留，同时新增层级/控件一致性/响应式改进。
"""
import re
from pathlib import Path

WEBUI = Path(__file__).resolve().parent.parent
HTML = (WEBUI / "index.html").read_text(encoding="utf-8")


def test_paper_style_tokens_preserved():
    style = re.search(r"<style>(.*?)</style>", HTML, re.S).group(1)
    for token in ("--paper:#FAFAF7", "--ink:#17181A", "--marker:#F4DE6A",
                  "var(--serif)", "var(--sans)"):
        assert token in style, "纸面风设计令牌缺失：%s" % token


def test_no_external_cdn_dependencies():
    assert not re.search(r'<link[^>]+href=["\']https?://', HTML, re.I)
    assert not re.search(r'<script[^>]+src=["\']https?://', HTML, re.I)
    assert 'window.__CN_TOKEN__="__CLASSNOTE_TOKEN__";' in HTML
    assert "authHeaders(" in HTML


def test_existing_ids_apis_and_security_flows_preserved():
    for dom_id in (
        "courses", "courseCounts", "toolNav", "toolProcess", "toolStandaloneCount",
        "toolTasksCount", "toolTrashCount", "newCourseBox", "newCourseBtn",
        "apiSettingsBox", "apiKeyInput", "saveApiKeyBtn", "testApiBtn",
        "deleteApiKeyBtn", "apiTestStatus", "apiKeyStatus",
        "runtimeBox", "runtimeStatus", "modelInventory", "modelDownloads",
        "portableTools", "openTour", "exportPortable", "stopPortable",
        "portableStatus", "stopPortableTop", "portableTour", "tourBack", "tourNext",
        "tourSkip", "tourTitle", "tourText", "tourStep",
        "serviceStoppedView", "view-course", "view-process", "view-standalone",
        "view-tasks", "view-trash", "courseSel", "processNewCourseBtn",
        "processNewCourseDialog", "processNewCourseCreate", "processNewCourseCancel",
        "pcId", "pcName", "pcDir", "pcLang", "pcCategory", "audioPath", "langSel",
        "courseModel", "courseDevice", "standaloneDevice", "runtimeDeviceSel", "deviceStatus",
        "startBtn", "dropZone", "jobBox", "processDeviceNote",
        "standaloneFile", "standaloneLang", "standaloneModel", "standaloneSummary",
        "standaloneStart", "standaloneUploadStatus", "standaloneTasks",
    ):
        assert ('id="%s"' % dom_id) in HTML, "既有 DOM ID 缺失：%s" % dom_id

    for api in (
        "/api/courses", "/api/process", "/api/standalone", "/api/upload",
        "/api/runtime", "/api/jobs", "/api/models/downloads",
        "/api/models/download", "/api/models/delete", "/api/settings/api-key",
        "/api/settings/api-key/delete", "/api/settings/test-connection",
        "/api/settings/device", "/api/portable/export", "/api/portable/stop",
        "/api/notes/trash", "/api/notes/rename",
    ):
        assert api in HTML, "既有接口调用缺失：%s" % api

    box = re.search(r'<details class="newcourse" id="apiSettingsBox">(.*?)</details>',
                    HTML, re.S).group(1)
    assert box.index('id="deleteApiKeyBtn"') < box.index('id="apiTestStatus"') < box.index('class="api-setting-note"')
    for cls in ('.api-test-status.ok', '.api-test-status.warn', '.api-test-status.err'):
        assert cls in HTML
    assert "showServiceStoppedView();" in HTML
    assert "try{window.close();}catch(e){}" in HTML


def test_layout_controls_and_dialog_polish():
    style = re.search(r"<style>(.*?)</style>", HTML, re.S).group(1)
    # 三栏比例与留白
    assert ".app{grid-template-columns:248px minmax(0,1fr) 220px;}" in style
    assert ".side{padding:34px 18px 44px 32px;}" in style
    # 字段分组与统一控件
    assert ".field{display:inline-flex;align-items:center;gap:8px;min-width:0;}" in style
    assert "min-height:36px;border-radius:var(--radius)" in style
    assert "--focus-ring:0 0 0 3px rgba(244,222,106,.55);" in style
    # 状态徽章与弹窗
    for cls in (".badge.ok", ".badge.warn", ".badge.err", ".badge.run",
                ".badge.recommended", ".badge.neutral"):
        assert cls in style
    assert "function stateBadgeClass(state)" in HTML
    assert 'id="processNewCourseClose"' in HTML
    assert "dialog.nc-dialog[open]{position:fixed;inset:0;margin:auto;}" in style
    assert "dialog.nc-dialog::backdrop{background:rgba(23,24,26,.42);}" in style
    # 长文本省略与空状态
    assert "text-overflow:ellipsis" in style
    assert ".main .empty{" in style
    assert "overflow-wrap:anywhere" in style


def test_responsive_breakpoints_and_stop_button_clearance():
    style = re.search(r"<style>(.*?)</style>", HTML, re.S).group(1)
    assert "@media (max-width:1240px)" in style
    assert "@media (max-width:960px)" in style
    assert "@media (max-width:820px)" in style
    assert "#stopPortableTop{top:10px;right:12px;padding:6px 10px;font-size:12px;}" in style
    # 窄屏侧栏顶部留出停止按钮高度，避免遮挡 wordmark
    assert "padding:64px 22px 22px;" in style


def test_browser_visual_fixes():
    """浏览器实测 5 项视觉 Bug 回归（1280x800 / 960x800）。"""
    style = re.search(r"<style>(.*?)</style>", HTML, re.S).group(1)
    # 1. 激活态「处理新录音」深底白字，排除 .toggle 被浅底覆盖
    assert '.tools button:not(.toggle)[aria-current="true"]{background:#F4F4EF;}' in style
    assert '.tools .toggle[aria-current="true"]{' in style
    assert 'background:var(--ink);color:var(--paper);border-color:var(--ink);font-weight:700;' in style
    # 2. 空容器不渲染空框
    assert ".rail:empty{display:none;}" in style
    assert ".api-test-status:empty," in style
    # 3. API 按钮层级与溢出换行
    assert '#testApiBtn{background:#fff;color:var(--ink);border:1px solid var(--ink);' in style
    assert '#deleteApiKeyBtn{background:#fff;color:var(--danger);border:1px solid var(--danger);' in style
    assert "overflow-wrap:anywhere;word-break:break-word;" in style
    assert 'placeholder="粘贴 API Key（加密保存）"' in HTML
    # 4. 模型行排版与推荐按钮
    assert '<div class="model-head"><strong>' in HTML
    assert '<div class="model-actions">' in HTML
    assert "#modelDownloads .go.recommend-go{" in style
    assert "#runtimeBox > summary{font-size:12.5px;word-break:keep-all;}" in style
    assert ".newcourse summary{display:block;line-height:32px;padding-right:4px;}" in style
    # 5. 课程下拉最小宽度
    assert 'class="field field-course"' in HTML
    assert ".field-course{flex:1 1 160px;min-width:140px;}" in style
