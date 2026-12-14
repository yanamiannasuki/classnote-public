# -*- coding: utf-8 -*-
"""UI 视图切换（侧栏工具入口）的结构回归测试。

设计约定（2026-12-14 用户敲定）：
  · 单录音处理 / 课程任务 / 课程笔记回收站 / 处理新录音 都收进左侧「工具」分组；
    点入口把中栏整屏切换成对应视图，不再常驻在笔记上方；
  · 工具入口在课程列表之后、「新建课程」之前；后三项带条数徽标；
  · 「处理新录音」保持黑底白字的主行动按钮样式；
  · 工具视图用 `#/standalone` `#/tasks` `#/trash` `#/process` 深链接；
  · 非课程视图隐藏右侧「本讲大纲」，主区收成两栏。

这些是**结构/标记**断言；真实点击、hash 切换、显隐与列数由无头 Chrome CDP 冒烟验证
（`_t6tmp/ui_smoke/`，不进 pytest 套件）。
"""
import re
from pathlib import Path

WEBUI = Path(__file__).resolve().parent.parent
HTML = (WEBUI / "index.html").read_text(encoding="utf-8")


def _view(view_id):
    m = re.search(r'<section class="view" id="view-%s"([^>]*)>(.*?)</section>' % re.escape(view_id),
                  HTML, re.S)
    assert m, "找不到 %s 视图" % view_id
    return m.group(0), m.group(1), m.group(2)


def test_sidebar_tools_group_is_between_courses_and_new_course():
    a = HTML.index('id="courses"')
    b = HTML.index('id="toolNav"')
    c = HTML.index('id="newCourseBox"')
    assert a < b < c, "工具分组应位于课程列表之后、新建课程之前"
    assert '<h2 class="tools-title">工具</h2>' in HTML


def test_four_tool_entries_with_badges():
    m = re.search(r'<ul class="tools" id="toolNav">(.*?)</ul>', HTML, re.S)
    assert m, "缺 #toolNav"
    nav = m.group(1)
    views = re.findall(r'data-view="([a-z]+)"', nav)
    assert views == ["process", "standalone", "tasks", "trash"], views
    for label in ["处理新录音", "单录音处理", "课程任务", "课程笔记回收站"]:
        assert label in nav
    # 后三项带计数徽标
    for badge in ["toolStandaloneCount", "toolTasksCount", "toolTrashCount"]:
        assert 'id="%s"' % badge in nav, "缺计数徽标 %s" % badge
    assert 'id="toolProcess"' in nav


def test_process_cta_keeps_primary_black_button_style():
    """「处理新录音」是黑底白字主按钮（保持原 .toggle 样式），且不是常驻内联展开。"""
    m = re.search(r'<ul class="tools" id="toolNav">(.*?)</ul>', HTML, re.S)
    nav = m.group(1)
    assert re.search(r'<button class="toggle" id="toolProcess"', nav)
    # 旧的右上角按钮 / 内联展开控制器已移除
    assert 'id="toggleProcess"' not in HTML
    assert 'class="toggle open"' not in HTML
    # 主按钮样式：黑底白字 + hover 反色（沿用原 .toggle）
    css = HTML
    assert ".tools .toggle{" in css
    assert "background:var(--ink);" in css
    assert ".tools .toggle:hover{background:transparent;color:var(--ink);}" in css
    assert ".tools .toggle[aria-current=\"true\"]{" in css


def test_five_views_and_only_course_visible_by_default():
    _, attrs, _ = _view("course")
    assert "hidden" not in attrs
    for v in ("process", "standalone", "tasks", "trash"):
        _, attrs, _ = _view(v)
        assert "hidden" in attrs, "%s 视图默认应隐藏" % v


def test_views_hold_expected_controls():
    _, _, course = _view("course")
    for needle in ['id="courseName"', 'id="courseCounts"', 'id="rail"', 'id="doc"']:
        assert needle in course, "课程视图缺 %s" % needle
    # 课程视图不再常驻单录音 / 回收站 / 课程任务 / 处理新录音表单
    for deprecated in ['id="standaloneTasks"', 'id="trashItems"', 'id="courseTasks"',
                       'id="audioPath"', 'id="toggleProcess"']:
        assert deprecated not in course, "课程视图不应再含 %s" % deprecated

    _, _, proc = _view("process")
    for needle in ['id="audioPath"', 'id="courseSel"', 'id="langSel"',
                   'id="courseModel"', 'id="startBtn"', 'id="dropZone"', 'id="jobBox"']:
        assert needle in proc, "处理新录音视图缺 %s" % needle

    _, _, sa = _view("standalone")
    for needle in ['id="standaloneFile"', 'id="standaloneLang"', 'id="standaloneModel"',
                   'id="standaloneSummary"', 'id="standaloneStart"',
                   'id="standaloneUploadStatus"', 'id="standaloneTasks"']:
        assert needle in sa, "单录音视图缺 %s" % needle

    _, _, tasks = _view("tasks")
    assert 'id="courseTasks"' in tasks

    _, _, trash = _view("trash")
    assert 'id="trashItems"' in trash

    # 旧的常驻区块/折叠条/内联表单已移除
    assert 'id="trashBox"' not in HTML
    assert 'class="trashbox"' not in HTML
    assert '<section class="process" id="process"' not in HTML
    assert 'id="standaloneTitle"' not in HTML
    assert 'id="courseTasksTitle"' not in HTML


def test_each_tool_view_has_back_to_course_button():
    for v in ("process", "standalone", "tasks", "trash"):
        _, _, body = _view(v)
        assert 'data-go-course' in body, "%s 视图缺返回课程按钮" % v
        assert "← 返回课程" in body
        assert '<div class="view-head">' in body


def test_non_course_views_hide_outline_and_widen_grid():
    css = HTML
    assert 'body:not([data-view="course"]) .outline{display:none;}' in css
    assert 'body:not([data-view="course"]) .app{grid-template-columns:236px minmax(0,1fr);}' in css
    assert 'body:not([data-view="course"]) .view{max-width:960px;}' in css
    assert '<body data-view="course">' in HTML


def test_js_view_routing_markers():
    js = HTML
    assert "const TOOL_VIEWS = ['process', 'standalone', 'tasks', 'trash'];" in js
    assert "function viewFromHash()" in js
    assert "if(raw.startsWith('#/'))" in js
    assert "function showView(view)" in js
    assert "document.body.dataset.view = view;" in js
    assert "function goView(view)" in js
    assert "function goCourse()" in js
    assert "function route()" in js
    assert "window.addEventListener('hashchange', route);" in js
    assert "document.querySelectorAll('[data-go-course]').forEach" in js
    assert "$('toolNav').addEventListener('click'" in js
    assert "function setToolCount(id, n)" in js
    # 计数在三个刷新点更新
    assert "setToolCount('toolStandaloneCount', jobs.length);" in js
    assert "setToolCount('toolTasksCount', jobs.length);" in js
    assert "setToolCount('toolTrashCount', items.length);" in js
    # boot 支持工具视图深链接
    assert "const initialView = viewFromHash();" in js
    assert "if(initialView !== 'course'){" in js
    # 工具视图里点课程 → selectCourse 主动切回课程视图；工具视图里刷新不抢 hash
    assert "async function selectCourse(c){\n  state.course = c; state.note = null; state.docKey = null;\n  showView('course');" in js
    assert "const inCourse = viewFromHash() === 'course';" in js
    # 工具视图里左右键不切讲次
    assert "if((document.body.dataset.view || 'course') !== 'course') return;" in js
    # 工具视图里不把课程标成当前
    assert "const inCourse = (document.body.dataset.view || 'course') === 'course';" in js


def test_standalone_go_button_has_primary_style():
    css = HTML
    assert ".standalone-form .go{" in css
    assert ".standalone-form .go:disabled{opacity:.4;cursor:default;}" in css


def test_any_finished_job_refreshes_course_list_and_opens_new_note():
    """连续提交多个任务时，任意一个结束都要刷新课程列表；当前课程的新笔记自动打开。

    回归（2026-12-15 实测）：安全教育2-1 完成时安全教育3 还在跑，
    旧逻辑只在「活动 → 全部空闲」时 refreshCourses，导致新笔记不出现在课程界面。
    """
    js = HTML
    # 记录上一轮活动任务 id，逐个比较
    assert "let courseActiveIds = null;" in js
    assert "const activeIds = new Set(jobs.filter(j => j.state === 'queued' || j.state === 'running')" in js
    assert "if(courseActiveIds.has(j.id) && !activeIds.has(j.id)) finished.push(j);" in js
    assert "courseActiveIds = activeIds;" in js
    assert "if(finished.length){" in js
    assert "await refreshCourses(noteFile);" in js
    # 完成的任务：只对当前课程、state=done 且有 outputs.note 的才传文件名
    assert "j.state === 'done' && j.outputs ? j.outputs.note : null" in js
    assert "j.courseName === state.course.name" in js
    assert "rel.split('/').pop()" in js
    # 旧的全空闲判断已移除
    assert "courseWasActive" not in js
    # refreshCourses 支持「优先打开某篇笔记」，且同篇已加载时不重复拉取
    assert "async function refreshCourses(preferredFile){" in js
    assert "const want = preferredFile && again.notes.some(n => n.file === preferredFile)" in js
    assert "const target = want ? again.notes.find(n => n.file === want)" in js
    assert "&& state.docKey === again.name + '/' + target.file){" in js
    assert "state.note = target;\n      syncMoveButtons();\n      return;" in js
    # pollJob 终态也带新笔记文件名
    assert "await refreshCourses(rel ? rel.split('/').pop() : null);" in js
