#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
收件箱监听器 —— 把录音丢进 inbox/ 就自动跑完整条流水线。

设计目标
--------
用户只需做一件事：**把录音文件放进 `inbox/`**（或用子文件夹区分课程）。
其余全自动：探测 → 按需预处理 → 转写 → 生成笔记 → 归档。

用法
----
    python src/watch_inbox.py                # 持续监听（默认每 20 秒扫一次）
    python src/watch_inbox.py --once         # 只扫一次就退出（适合手动/计划任务）
    python src/watch_inbox.py --dry-run      # 只报告会做什么，不实际执行
    python src/watch_inbox.py --force 文件名  # 忽略"已处理"记录，强制重跑

如何指定课程（两种方式，优先用第一种）
--------------------------------------
1. **放子文件夹**（推荐，最明确）：
       inbox/calc-2/xxx.m4a
       inbox/insert-kaoyan/xxx.m4a
2. **靠文件名匹配** courses.yaml 里的 aliases：
       inbox/考研数学第二次.m4a    → 匹配到 insert-kaoyan

若两种都识别不出，文件会被**留在原地**并在日志里提示，
不会瞎猜课程（猜错会把笔记写错地方）。

自动决策逻辑（复用本项目实测踩过的坑）
--------------------------------------
- 音量 < −30 dB            → 先做 --loudnorm
- VAD 一致性差异明显        → 用 --vad off（防漏检，见 notes.md 四之三）
- 否则                     → 用默认 --vad chunked
- 课程 language=auto       → 加 --language auto（中英混排的课）
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time

# ---- 必备前置导入（顺序不能改）----
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dll_paths   # noqa: E402,F401
import av_compat   # noqa: E402,F401

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INBOX = os.path.join(PROJECT, "inbox")
STATE_FILE = os.path.join(PROJECT, ".tmp", "inbox_state.json")
LOG_DIR = os.path.join(PROJECT, "logs")

AUDIO_EXTS = {".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg", ".wma", ".mp4"}

# 小于此大小的音频一律跳过（防误传：实测有过一次 24 字节的测试 txt）
MIN_AUDIO_BYTES = 100 * 1024        # 100 KB

# 处理状态：待处理 → 处理中 → 完成（写成状态文件，崩溃后能重试）
ST_PENDING = "pending"
ST_RUNNING = "running"
ST_DONE = "done"
ST_FAILED = "failed"


def log(msg):
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)


def load_state():
    if os.path.isfile(STATE_FILE):
        try:
            with io.open(STATE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def file_key(path):
    """稳定标识：绝对路径 + 大小（size 变化说明还在写入）"""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = -1
    return f"{os.path.abspath(path)}|{size}"


def file_digest(path, chunk=1024 * 1024):
    """算文件内容的 sha256（分块读，不会把大录音整个读进内存）。

    返回十六进制摘要；读失败返回 None。
    """
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while True:
                block = fh.read(chunk)
                if not block:
                    break
                h.update(block)
    except OSError:
        return None
    return h.hexdigest()


def archive_audio(src, course_dir):
    """把处理完的原始录音从 inbox/ 归档到 audio/<课程>/。

    ★ 为什么归档而不是删除
    ------------------------------------------------------------------
    原始录音是**唯一的源材料**：转写质量不好时可以换参数重跑，
    笔记有疑问时可以回去听。删掉就永久失去了。
    所以只"移出 inbox"，不删除。

    归档位置：audio/<课程>/（项目根，**不在 Obsidian 库内**，也在 git 外）

    ★ 重名处理（2026-12 修正）
    ------------------------------------------------------------------
    旧实现把「同名 + 同大小」当成重复文件，然后 `os.remove(src)` ——
    这是**不可逆删除**，而且判据根本不成立：两个不同的录音完全可能同名同大小
    （比如同样长度的两段课堂开头）。一旦删错，源材料就没了。

    现在的规则：
      · 目标不存在            → 直接移过去
      · 目标存在、**内容相同** → 认为确实重复；但**保留** inbox 里的这份，
                                只记一条日志（不做不可逆删除）
      · 目标存在、内容不同     → 换一个带时间戳的名字，两份都留下

    返回归档后的路径；失败返回 None。
    """
    try:
        dest_dir = os.path.join(PROJECT, "audio", course_dir)
        os.makedirs(dest_dir, exist_ok=True)
        name = os.path.basename(src)
        dest = os.path.join(dest_dir, name)

        if os.path.exists(dest):
            if file_digest(src) == file_digest(dest):
                # 内容完全一致：确实是同一份录音，已经归档好了。
                # 但**不删** inbox 里的副本 —— 删除是不可逆的，
                # 而这里的收益只是"少一个文件"。
                log(f"  ℹ️ 归档目标已存在且内容相同：{os.path.basename(dest)}")
                log("     inbox 里的这份保留未删（确认无用后可手动清理）")
                return dest

            # 同名但内容不同 —— 绝不能覆盖，换名字
            stem, ext = os.path.splitext(name)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            for i in range(1000):
                suffix = "" if i == 0 else f"-{i}"
                candidate = os.path.join(dest_dir, f"{stem}_{stamp}{suffix}{ext}")
                if not os.path.exists(candidate):
                    dest = candidate
                    break
            else:
                dest = os.path.join(
                    dest_dir, f"{stem}_{stamp}_{int(time.time() * 1000) % 100000}{ext}")

        shutil.move(src, dest)
        return dest
    except OSError as e:
        log(f"  ⚠️ 归档原录音失败（文件仍留在 inbox/）: {e}")
        return None


def load_courses():
    """读取 courses.yaml（复用 summarize.py 的解析器，避免重复实现）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "summarize", os.path.join(PROJECT, "src", "summarize.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    defaults, courses = m.parse_courses_yaml(os.path.join(PROJECT, "courses.yaml"))
    return m, defaults, courses


def detect_course(path, courses, inbox_root):
    """判断文件属于哪门课。返回 (course_dict, 依据说明) 或 (None, 原因)。

    优先级：
      1. inbox 下的子文件夹名（精确匹配 id / name / aliases）
      2. 文件名匹配 aliases
    """
    # ---- 1. 子文件夹 ----
    rel = os.path.relpath(path, inbox_root)
    parts = rel.split(os.sep)
    if len(parts) > 1:
        folder = parts[0]
        for c in courses:
            # 子文件夹可用：id / data_dir（中文目录名）/ name / aliases
            cands = {c.get("id", ""), c.get("name", ""),
                     c.get("data_dir", "")}
            cands |= set(c.get("aliases") or [])
            if folder in cands:
                return c, f"子文件夹「{folder}」"

    # ---- 2. 文件名 ----
    name = os.path.basename(path)
    hits = []
    for c in courses:
        for a in (c.get("aliases") or []):
            if a and a in name:
                hits.append((len(a), c, a))
    if hits:
        # 取最长的别名（更具体）
        hits.sort(key=lambda x: -x[0])
        _, c, a = hits[0]
        return c, f"文件名含「{a}」"

    return None, "无法识别课程（请放进以课程 id 命名的子文件夹）"


def run(cmd, logfile):
    """执行命令并把输出同时写到日志文件。"""
    with io.open(logfile, "a", encoding="utf-8") as lf:
        lf.write("\n" + "=" * 70 + "\n")
        lf.write(" ".join(f'"{c}"' if " " in c else c for c in cmd) + "\n")
        lf.write("=" * 70 + "\n")
        lf.flush()
        r = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT)
    return r.returncode


def decide_and_process(path, course, summarize_mod, defaults, dry_run=False):
    """对单个音频文件跑完整流水线。返回 (成功?, 说明)。"""
    cid = course["id"]
    # ★ 目录名用 data_dir（可为中文），而**命令行参数仍用 id**（英文，稳定）
    ddir = course.get("data_dir") or cid
    name = os.path.basename(path)
    stem = os.path.splitext(name)[0]
    py = sys.executable
    # ★ 目录约定（2026-10-16 调整）：
    #   转写稿 → transcripts/<课程>/    （中间产物，**不在 Obsidian 库里**）
    #   笔记   → data/<课程>/notes/     （成品，Obsidian 库根只留这个）
    tr_dir = os.path.join(PROJECT, "transcripts", ddir)
    nt_dir = os.path.join(PROJECT, "data", ddir, "notes")
    os.makedirs(tr_dir, exist_ok=True)
    os.makedirs(nt_dir, exist_ok=True)
    logfile = os.path.join(LOG_DIR, f"inbox_{cid}_{int(time.time())}.log")

    # ---- 1. 探测 ----
    log(f"  ① 探测音频 ...")
    probe_log = os.path.join(LOG_DIR, "inbox_probe.log")
    rc = run([py, os.path.join(PROJECT, "src", "transcribe.py"),
              "--probe", path, "--no-vad-check"], probe_log)
    if rc != 0:
        return False, "探测失败（详见 logs/inbox_probe.log）"

    txt = io.open(probe_log, encoding="utf-8", errors="replace").read()
    import re
    m_mean = re.search(r"平均音量:\s*(-?[\d.]+) dB", txt)
    m_speech = re.search(r"静音占比:\s*(\d+)%", txt)
    m_dur = re.search(r"时长\s*:\s*([\d:]+)", txt)
    mean_db = float(m_mean.group(1)) if m_mean else None
    silence_pct = int(m_speech.group(1)) if m_speech else None
    dur = m_dur.group(1) if m_dur else "?"
    log(f"     时长 {dur}，平均音量 {mean_db} dB，静音 {silence_pct}%")

    # ---- 2. 决定预处理与 VAD 模式 ----
    src = path
    need_norm = mean_db is not None and mean_db < -30
    if need_norm:
        # 归一化产物放在 .cache 下（用 id，避免中文路径与其它工具冲突）
        norm_dir = os.path.join(PROJECT, ".cache", "audio", cid)
        os.makedirs(norm_dir, exist_ok=True)
        norm = os.path.join(norm_dir, stem + "_norm.m4a")
        log(f"  ② 音量偏小（{mean_db} dB < -30），先做响度归一化 ...")
        if not dry_run:
            rc = run([py, os.path.join(PROJECT, "src", "preprocess.py"),
                      path, "--loudnorm", "--out", norm], logfile)
            if rc != 0:
                return False, "归一化失败"
            src = norm
    else:
        log("  ② 音量正常，跳过归一化")

    # VAD 一致性（对可疑录音才检查，省时间）
    vad_args = []
    if silence_pct is not None and silence_pct > 50:
        log(f"     静音占比 {silence_pct}% 偏高，检查 VAD 一致性 ...")
        if not dry_run:
            r = subprocess.run(
                [py, os.path.join(PROJECT, "src", "transcribe.py"),
                 "--probe", path], capture_output=True, encoding="utf-8",
                errors="replace")
            out = (r.stdout or "") + (r.stderr or "")
            if "两种 VAD 结果差异明显" in out:
                log("     ⚠️ VAD 不一致 → 使用 --vad off（防漏检）")
                vad_args = ["--vad", "off"]
            else:
                log("     ✅ VAD 一致 → 使用默认分块模式")
    else:
        log("     静音占比正常 → 使用默认分块 VAD")

    # ---- 3. 转写 ----
    lang = course.get("language", defaults.get("language", "zh"))
    tr_cmd = [py, os.path.join(PROJECT, "src", "transcribe.py"), src,
              "--out-dir", tr_dir, "--formats", "txt,srt,json"] + vad_args
    if lang == "auto":
        tr_cmd += ["--language", "auto"]
        log("  ③ 转写中（--language auto，混语言课）...")
    else:
        log("  ③ 转写中 ...")
    if dry_run:
        log(f"     [dry-run] 将执行: {' '.join(tr_cmd[-8:])}")
    else:
        rc = run(tr_cmd, logfile)
        if rc != 0:
            return False, "转写失败"

    # 归一化后输出名会带 _norm，统一改成原名
    tr_path = os.path.join(tr_dir, stem + ".txt")
    if need_norm and not dry_run:
        for ext in ("txt", "srt", "json"):
            cand = os.path.join(tr_dir, stem + "_norm." + ext)
            tgt = os.path.join(tr_dir, stem + "." + ext)
            if os.path.isfile(cand):
                os.replace(cand, tgt)

    if not dry_run and not os.path.isfile(tr_path):
        return False, f"没找到转写输出 {tr_path}"

    # ---- 4. 生成笔记 ----
    log("  ④ 生成笔记 ...")
    sm_cmd = [py, os.path.join(PROJECT, "src", "summarize.py"),
              tr_path, "--course", cid,
              # ★ summarize.py 默认不覆盖已有笔记（可能被手工改过）。
              #   收件箱走到这一步说明是明确的"处理/重跑"意图，要求覆盖。
              "--force"]
    if dry_run:
        log(f"     [dry-run] 将执行: summarize.py --course {cid}")
    else:
        rc = run(sm_cmd, logfile)
        if rc != 0:
            return False, "生成笔记失败（API 可能中断，可重跑）"

    return True, f"完成 → data/{ddir}/notes/{stem}_笔记.md"


def scan_once(state, courses, summarize_mod, defaults, dry_run, force_names,
              keep_inbox=False):
    """扫一次 inbox，处理所有新文件。返回处理数。

    `keep_inbox`
        处理成功后是否把原录音留在 inbox/。默认 False（归档到 audio/<课程>/）。
        ★ 它必须作为**显式参数**传进来：这里是模块级函数，看不到 main() 的
          argparse 结果。早期版本直接写 `args.keep_inbox`，`args` 在这个作用域
          并不存在 —— `--once` 会在笔记生成完之后崩在归档那一步，持续监听模式
          则被外层 except 吞掉，原录音永远不归档且没有任何提示。
    """
    if not os.path.isdir(INBOX):
        os.makedirs(INBOX, exist_ok=True)
        return 0

    found = []
    for root, dirs, files in os.walk(INBOX):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if f.startswith("."):
                continue
            ext = os.path.splitext(f)[1].lower()
            if ext in AUDIO_EXTS:
                found.append(os.path.join(root, f))

    if not found:
        return 0

    handled = 0
    for path in sorted(found):
        key = file_key(path)
        name = os.path.basename(path)

        # 太小的文件跳过（防误传：实测有过 24 字节的测试文件）
        try:
            sz = os.path.getsize(path)
        except OSError:
            continue
        if sz < MIN_AUDIO_BYTES:
            log(f"⏭️ 跳过过小的文件（{sz} 字节 < {MIN_AUDIO_BYTES}）: {name}")
            continue

        # 强制重跑
        forced = any(fn in name for fn in force_names)
        rec = state.get(key)
        if rec and rec.get("status") == ST_DONE and not forced:
            continue
        if rec and rec.get("status") == ST_RUNNING and not forced:
            # 上次处理到一半崩了 → 允许重试
            log(f"检测到上次未完成的文件，将重试: {name}")

        # 等文件稳定（避免处理还在写入的文件）
        try:
            s1 = os.path.getsize(path)
            time.sleep(3)
            s2 = os.path.getsize(path)
            if s1 != s2:
                log(f"文件仍在写入，跳过本次: {name}")
                continue
        except OSError:
            continue

        course, why = detect_course(path, courses, INBOX)
        log("")
        log("=" * 66)
        log(f"发现新录音: {name}")
        log(f"  识别课程: {course['name'] if course else '❌ 失败'}（依据：{why}）")
        log("=" * 66)
        if course is None:
            log("  ⏭️ 跳过 —— 无法识别课程。")
            log(f"     请把文件移动到 {INBOX}\\<课程id>\\ 下，例如:")
            for c in courses[:3]:
                log(f"        inbox/{c['id']}/")
            continue

        # ★ 已有产出就跳过（避免重复转写、重复花 API 费用）
        ddir0 = course.get("data_dir") or course["id"]
        stem0 = os.path.splitext(name)[0]
        tr0 = os.path.join(PROJECT, "transcripts", ddir0, stem0 + ".txt")
        nt0 = os.path.join(PROJECT, "data", ddir0, "notes",
                           stem0 + "_笔记.md")
        if os.path.isfile(tr0) and os.path.isfile(nt0) and not forced:
            log(f"  ⏭️ 已有产出，跳过：")
            log(f"       转写稿 {os.path.relpath(tr0, PROJECT)}")
            log(f"       笔记   {os.path.relpath(nt0, PROJECT)}")
            log(f"     （要强制重跑：--force \"{stem0}\"）")
            state[key] = {"status": ST_DONE, "name": name,
                          "course": course["id"],
                          "message": "已存在产出，跳过", "finished": time.time()}
            if not dry_run:
                save_state(state)
            continue

        state[key] = {"status": ST_RUNNING, "name": name,
                      "course": course["id"], "started": time.time()}
        if not dry_run:
            save_state(state)

        ok, msg = decide_and_process(path, course, summarize_mod, defaults, dry_run)
        log(f"  结果: {'✅' if ok else '❌'} {msg}")
        handled += 1
        # ★ dry-run 不写状态 —— 否则"预演"会被当成"已完成"，
        #   真跑时被跳过（实测踩过：dry-run 后真跑没反应）
        if dry_run:
            log("  （dry-run：未记录状态，未实际执行）")
            continue
        state[key] = {"status": ST_DONE if ok else ST_FAILED, "name": name,
                      "course": course["id"], "message": msg,
                      "finished": time.time()}
        save_state(state)

        # ★ 处理成功后把原始录音归档到 audio/<课程>/（库外），保持 inbox/ 干净
        if ok and not keep_inbox:
            ddir_mv = course.get("data_dir") or course["id"]
            archived = archive_audio(path, ddir_mv)
            if archived:
                log(f"  已归档原录音 → {os.path.relpath(archived, PROJECT)}")
    return handled


def main():
    ap = argparse.ArgumentParser(
        description="收件箱监听：放进 inbox/ 就自动转写并生成笔记")
    ap.add_argument("--once", action="store_true", help="只扫一次就退出")
    ap.add_argument("--interval", type=int, default=20, help="扫描间隔（秒）")
    ap.add_argument("--dry-run", action="store_true", help="只报告不执行")
    ap.add_argument("--force", action="append", default=[],
                    help="强制重跑（按文件名包含匹配，可多次指定）")
    ap.add_argument("--keep-inbox", action="store_true",
                    help="处理完不要把原录音归档到 audio/<课程>/（默认会归档，"
                         "让 inbox/ 保持干净）")
    args = ap.parse_args()

    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(INBOX, exist_ok=True)

    log("=" * 66)
    log("收件箱监听器")
    log("=" * 66)
    log(f"  收件箱: {INBOX}")
    log(f"  用法  : 把录音放进 inbox/ 或 inbox/<课程id>/")
    log(f"  模式  : {'单次扫描' if args.once else f'持续监听（每 {args.interval}s）'}"
        f"{'（dry-run）' if args.dry_run else ''}")
    log("")

    summarize_mod, defaults, courses = load_courses()
    log(f"  已加载 {len(courses)} 门课程: "
        + ", ".join(c["id"] for c in courses))
    log("")

    state = load_state()

    if args.once:
        n = scan_once(state, courses, summarize_mod, defaults,
                      args.dry_run, args.force, keep_inbox=args.keep_inbox)
        log("")
        log(f"本次处理 {n} 个文件。")
        return 0

    try:
        while True:
            try:
                scan_once(state, courses, summarize_mod, defaults,
                          args.dry_run, args.force,
                          keep_inbox=args.keep_inbox)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                log(f"⚠️ 扫描出错（继续监听）: {type(e).__name__}: {e}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        log("")
        log("已停止监听（Ctrl+C）。")
        return 0


if __name__ == "__main__":
    sys.exit(main())
