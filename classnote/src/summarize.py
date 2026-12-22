#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
第二环：把转写稿整理成课堂笔记（调用 DeepSeek API）。

设计要点
--------
1. **零第三方依赖**：只用标准库 urllib，不装 openai SDK。
   原因：本机 pip 在沙箱下有只读文件删除问题（Errno 13），
   而且少一个依赖就少一个失败点。

2. **一次性输入，不分段**：deepseek-flash 上下文 1M token，
   一份 2 小时课的转写稿约 2.4 万 token，远低于上限。
   这正好解决了本地 7B 模型"只看得到后半段"的根本问题。

3. **提示词针对本项目的输入特征设计**（实测数据）：
   - 平均行长仅 9.7 字符 → 输入是**碎片断句**，需要重建连贯句子
   - 标点极少（3,266 行只有 146 个逗号）→ 需要补标点
   - 口水词多（"呢" 212 次）→ 需要删除
   - 同音错字（教权/教材、特朙普/特朗普、涵/函）→ 需要修正
   - 已是简体（繁体字仅 29 个）→ 不需要繁简转换

4. **成本可控**：输出用量与费用，便于核对。

用法
----
推荐：在项目根目录建 `.env` 文件（**已被 .gitignore 排除，不会提交**）：

    DEEPSEEK_API_KEY=sk-你的key

然后直接运行：

    python summarize.py "转写稿.txt"

Key 的查找优先级（先找到的先用）：
    1. 命令行 --api-key
    2. .env 文件（项目根目录）
    3. 环境变量 DEEPSEEK_API_KEY

安全说明
--------
* 本脚本**从不打印 API Key**，只把它放进请求头 `Authorization: Bearer`。
* `.env` 已在 .gitignore 中，不会被提交到仓库。
* 每个使用者应填**自己的** Key，项目内不含任何真实 Key。
"""
import argparse
import datetime
import http.client
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://api.deepseek.com"
API_URL = DEFAULT_BASE_URL + "/chat/completions"
DEFAULT_MODEL = "deepseek-flash"

# ---- 官方定价（元 / 百万 token），据 api-docs.deepseek.com/zh-cn/quick_start/pricing ----
# ★ 价格会随服务方调价而失效，所以：
#   1. 标上**生效日期**，日志里也会带上，方便判断"这个估算还准不准"；
#   2. 允许项目根下的 `pricing.json` 覆盖（结构同下），不用改代码；
#   3. 所有对外文案统一用"**估算**成本"，不要写成实付金额。
PRICING_EFFECTIVE_DATE = "2026-10"
PRICING = {
    "deepseek-flash": {
        "cache_hit":  {"peak": 0.04, "off": 0.02},
        "cache_miss": {"peak": 2.0,  "off": 1.0},
        "output":     {"peak": 8.0,  "off": 4.0},
    },
    "deepseek-v4-pro": {
        "cache_hit":  {"peak": 0.30, "off": 0.15},
        "cache_miss": {"peak": 9.0,  "off": 4.5},
        "output":     {"peak": 27.0, "off": 13.5},
    },
}


def load_pricing(root=None):
    """返回定价表：内置默认 + `<项目根>/pricing.json` 的覆盖。

    ★ 为什么允许覆盖：官方调价后用户不该被逼着改源码。
      文件格式与 PRICING 一致，只需写要覆盖的那几项，例如：

          {"effectiveDate": "2026-12",
           "models": {"deepseek-flash": {"output": {"peak": 9.0}}}}

      解析失败一律退回内置默认（计价只是参考，不能让它把主流程搞挂）。
    """
    table = {name: {kind: dict(tiers) for kind, tiers in spec.items()}
             for name, spec in PRICING.items()}
    effective = PRICING_EFFECTIVE_DATE

    base = root or find_project_root()
    path = os.path.join(base, "pricing.json")
    if not os.path.isfile(path):
        return table, effective

    try:
        with io.open(path, encoding="utf-8") as fh:
            raw = fh.read()
        # 允许 `#` 开头的注释行（JSON 标准不支持注释，
        # 但配置文件里不让人写注释太不友好；这里手工剥掉整行注释）
        cleaned = "\n".join(
            line for line in raw.splitlines()
            if not line.lstrip().startswith("#"))
        data = json.loads(cleaned) if cleaned.strip() else None
    except (OSError, ValueError):
        return table, effective
    if not isinstance(data, dict):
        return table, effective

    if isinstance(data.get("effectiveDate"), str) and data["effectiveDate"].strip():
        effective = data["effectiveDate"].strip()

    models = data.get("models")
    if isinstance(models, dict):
        for name, spec in models.items():
            if not isinstance(spec, dict) or name not in table:
                continue
            for kind, tiers in spec.items():
                if kind not in table[name] or not isinstance(tiers, dict):
                    continue
                for tier, value in tiers.items():
                    if tier in table[name][kind] and isinstance(value, (int, float)):
                        table[name][kind][tier] = float(value)
    return table, effective

# ---- 峰谷时段（北京时间）----
# 官方规则：00:30–08:30 为空闲时段，价格约为峰时的一半；其余时间为峰时。
# 历史 bug：早期版本无论几点都按 "off" 计价，导致峰时跑完报的成本只有实际的一半。
OFF_PEAK_START_MIN = 0 * 60 + 30    # 00:30
OFF_PEAK_END_MIN = 8 * 60 + 30      # 08:30


def is_off_peak(now=None):
    """当前（本地时间，应为北京时间）是否处于空闲时段。"""
    t = now or datetime.datetime.now()
    hm = t.hour * 60 + t.minute
    return OFF_PEAK_START_MIN <= hm < OFF_PEAK_END_MIN


def price_tier(now=None):
    """返回 (档位 "off"/"peak", 人类可读说明)。"""
    if is_off_peak(now):
        return "off", "空闲时段 00:30–08:30"
    return "peak", "峰时 08:30–次日 00:30（约为空闲价的 2 倍）"

SYSTEM_PROMPT = """你是一位严谨的课堂笔记整理助手，专门处理语音转文字的课堂录音稿。

输入稿的特点（这些是已知的、必须处理的）：
1. 由语音识别逐句生成，**句子被切得很碎**，平均每行不到 10 个字，
   常常一句话被拆成好几行。
2. **标点严重缺失**，几乎没有句号和问号。
3. 充满口语：口头禅（"啊""呢""对吧""这个"）、重复、自我更正。
4. **存在同音错字**，尤其专有名词，例如：
   - "中才" → 应为"中财"（中央财经大学）
   - "教权""教才""教采""校材" → 应为"教材"
   - "特朙古""特朙普" → 应为"特朗普"
5. 内容以简体中文为主，可能夹杂少量繁体字。

你的任务：
把这份碎片化的逐字稿，整理成一份**通顺、有结构、可阅读**的课堂笔记。

具体要求：
- **重建连贯句子**：把被切碎的片段合并成完整句子，补上正确的标点。
- **删除口语杂质**：去掉口头禅、重复、无意义的语气词和卡壳。
- **修正明显的同音错字**，特别是专有名词、人名、机构名、书名、数字。
- **保留全部知识点**：概念、定义、例子、数据、结论、作业要求都不能丢。
- **不要编造**：原文没有的内容绝对不要添加。若某处转写实在无法理解，
  可保留原意并标注 `（此处录音不清）`，绝不臆测。
- **保留讲课的逻辑顺序**，用 Markdown 标题分级组织。
- **不要逐行翻译式改写**，要真正理解后重新组织语言。

★ 关于年份、日期与数字的忠实性规则（重要）：
输入稿是口语，"年份"常以省略式出现，例如老师说"六四年""九八年""五七年"。
你必须遵守：
1. **原稿给出的数字，一律原样保留**，不要改动、不要"修正"。
2. **口语省略式可以规范化**，但必须标注来源。例如原稿"六四年" →
   写成 `1964年`。这种规范化的依据来自原稿本身，因此**直接写即可**。
3. **原稿只说了事件、没说年份时，不要补充年份**。例如原稿只说
   "国共第一次合作"而没提年份 → 就写"国共第一次合作"，**不要写成
   "1924年，国共第一次合作"**。若你判断补上年份对理解有帮助，
   必须加括号标注：`国共第一次合作（年份原稿未提及）`。
4. **发现原稿数字明显有误时**，保留原说法并用括号加注。例如原稿
   "1911年五四运动" → 写成 `1911年五四运动（注：五四运动应为1919年，
   原稿如是说）`。
5. 上述规则同样适用于：年代、月份、日期、数量、金额、序号。

输出格式（Markdown，只要正文，不要任何前言或说明）：
# <课程主题>

## 一、<小节标题>
（正文段落，通顺的中文）

## 二、<小节标题>
...

## 关键要点
- （3-8 条，本课的精华）

## 名词与概念
| 术语 | 说明 |
|---|---|
| ... | ... |

## 作业与提醒
（若原稿中有，没有则省略此节）
"""

# 用户提示词：指令放在长文之后，便于命中上下文缓存
USER_INSTRUCTION = """请按上面的要求，整理下面这份课堂录音转写稿。

输出要求再强调一次：
- 通顺的简体中文，标点完整
- 修正同音错字（专有名词尤其重要）
- 保留全部知识点，不编造
- 遇到外语段落保留原文语言（不要翻译）
- Markdown 格式，直接从 `# 标题` 开始，不要任何前言

========== 转写稿开始 ==========
{transcript}
========== 转写稿结束 ==========
"""

# 多段录音合并时的说明（同一门课被录成多个文件时使用）
PARTS_HEAD = """请按上面的要求，整理下面这份课堂录音转写稿。

★ 重要：这是**同一次课**的录音，因录制中断被分成了 {n} 个片段（按时间顺序排列）。
请把它们**当作一份完整的转写稿**来整理，产出一份**连贯统一的笔记**：
  · 不要为每个片段单独分节，也不要重复写标题
  · 各片段之间是连续的内容，按讲课的自然逻辑合并组织
  · 如某处因中断而不连贯，按实际情况处理即可

输出要求：
- 通顺的简体中文，标点完整
- 修正同音错字（专有名词尤其重要）
- 保留全部知识点，不编造
- 遇到外语段落保留原文语言（不要翻译）
- Markdown 格式，直接从 `# 标题` 开始，不要任何前言

★ 再次提醒：以下是多段录音，请合并成**一份**笔记，不要分成多份。
"""


def build_user_prompt(transcripts, part_names=None, gap_notes=None):
    """组装用户提示词。

    transcripts : 转写稿正文列表（按时间顺序）。
                  长度 > 1 时进入"多段合并"模式。
    part_names  : 各段文件名（仅用于标注）
    gap_notes   : 段与段之间的缺失说明，如 ["约 2-3 分钟", None]
    """
    n = len(transcripts)
    if n == 1:
        return USER_INSTRUCTION.format(transcript=transcripts[0])

    # 契约收紧：gap_notes 允许 None / 字符串 / 列表
    # （历史上曾因类型约定不清导致调用方传字符串时行为意外）
    if isinstance(gap_notes, str):
        gap_notes = [gap_notes]
    if gap_notes is not None and not isinstance(gap_notes, (list, tuple)):
        raise TypeError(
            f"gap_notes 应为 None / str / list，实际 {type(gap_notes).__name__}")

    chunks = []
    for i, t in enumerate(transcripts):
        name = (part_names[i] if part_names and i < len(part_names)
                else f"第{i+1}段")
        chunks.append(
            f"========== 片段 {i+1}/{n}（{name}）开始 ==========\n"
            f"{t}\n"
            f"========== 片段 {i+1}/{n}（{name}）结束 =========="
        )
        if i < n - 1 and gap_notes and i < len(gap_notes) and gap_notes[i]:
            chunks.append(
                f"【录制中断：此处缺失约 {gap_notes[i]}，"
                f"以下为中断后重新开始录制的内容】"
            )
    body = "\n\n".join(chunks)
    return PARTS_HEAD.format(n=n) + f"\n========== 转写稿开始 ==========\n{body}\n========== 转写稿结束 ==========\n"


def log(msg):
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def load_dotenv(path):
    """极简 .env 解析器（不依赖 python-dotenv）。

    支持：
        KEY=value
         KEY = value          （容忍空格）
        # 注释行
        export KEY=value      （容忍 export 前缀）
        值两侧的单/双引号会被去掉

    返回 dict。文件不存在则返回空 dict。
    """
    env = {}
    if not os.path.isfile(path):
        return env
    with io.open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.lower().startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k:
                env[k] = v
    return env


def find_project_root():
    """从本脚本位置推断项目根目录（src 的上一级）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(os.environ.get("CLASSNOTE_DATA_ROOT") or os.path.dirname(here))


def resolve_setting(cli_value, env_key, dotenv, default, project_value=None):
    """按统一优先级取一个配置项。

    命令行 > .env > 环境变量 > courses.yaml 的 defaults > 内置默认

    ★ 为什么要有这个函数：`.env.example` 早就声明了 `DEEPSEEK_MODEL` 和
      `DEEPSEEK_BASE_URL`，`courses.example.yaml` 早就声明了 `summary_model`，
      但代码从来没读过它们 —— 用户照着模板填了却不生效，属于"配置漂移"。
      这里把优先级用同一套规则实现，并在启动日志里打印每一项的实际来源。
    """
    if cli_value:
        return cli_value, "命令行参数"
    if dotenv and dotenv.get(env_key):
        return dotenv[env_key], ".env 文件"
    if os.environ.get(env_key):
        return os.environ[env_key], "环境变量"
    if project_value:
        return project_value, "courses.yaml defaults"
    return default, "内置默认值"


def load_project_dotenv():
    """读取项目根目录下的 .env，返回 (dict, path)。"""
    path = os.path.join(find_project_root(), ".env")
    return load_dotenv(path), path


def resolve_api_key(cli_key, dotenv=None, dotenv_path=None):
    """按优先级查找 API Key：命令行 > Web UI 本机密钥 > .env > 环境变量。

    返回 (key, 来源说明)。找不到时 key 为 None。
    """
    if cli_key:
        return cli_key, "命令行参数"

    # Web UI 从 Windows 当前用户 DPAPI 密钥库读取后，只注入当前子进程环境；
    # 明文不会写入 .env、命令行参数或任务日志。
    if os.environ.get("CLASSNOTE_UI_API_KEY"):
        return os.environ["CLASSNOTE_UI_API_KEY"], "Web UI 本机加密设置"

    if dotenv is None:
        dotenv, dotenv_path = load_project_dotenv()
    if dotenv.get("DEEPSEEK_API_KEY"):
        return dotenv["DEEPSEEK_API_KEY"], ".env 文件（%s）" % dotenv_path

    if os.environ.get("DEEPSEEK_API_KEY"):
        return os.environ["DEEPSEEK_API_KEY"], "环境变量 DEEPSEEK_API_KEY"

    return None, None


# ---------------------------------------------------------------------
# 最小 courses.yaml 解析器
# ---------------------------------------------------------------------
# 为什么不用 PyYAML：第二环的架构优势就是**零第三方依赖**
# （只想用笔记功能的人不必装 3GB 的 CUDA 环境）。
# courses.yaml 的结构是受控的（只有两层 + 列表），手写解析足够可靠。
# ---------------------------------------------------------------------

def parse_courses_yaml(path):
    """解析 courses.yaml。

    返回 (defaults: dict, courses: list[dict])。
    只支持本项目用的受限结构：
        defaults:
          key: value
        courses:
          - id: xxx
            name: yyy
    """
    defaults = {}
    courses = []
    current = None
    section = None

    if not os.path.isfile(path):
        return defaults, courses

    with io.open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.rstrip("\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue

            if not line.startswith((" ", "\t")):
                # 顶层键
                if stripped.startswith("defaults:"):
                    section = "defaults"
                elif stripped.startswith("courses:"):
                    section = "courses"
                else:
                    section = None
                continue

            if section == "defaults":
                if ":" in stripped:
                    k, v = stripped.split(":", 1)
                    defaults[k.strip()] = _parse_value(v.strip())
            elif section == "courses":
                if stripped.startswith("- "):
                    # 新课程项
                    current = {}
                    courses.append(current)
                    rest = stripped[2:].strip()
                    if ":" in rest:
                        k, v = rest.split(":", 1)
                        current[k.strip()] = _parse_value(v.strip())
                elif current is not None and ":" in stripped:
                    k, v = stripped.split(":", 1)
                    current[k.strip()] = _parse_value(v.strip())

    return defaults, courses


def _parse_value(v):
    """解析一个 YAML 值：支持标量、引号、行内列表 `[a, b, c]`。

    ★ 实测踩过的 bug：本项目在 courses.yaml 里用了
        aliases: ["高等数学", "高数"]        ← 行内列表
    但解析器只当字符串处理，于是下游 `set(aliases)` 把字符串
    **逐字符拆开**，得到 {'[','"','军','事','理',...} ——
    结果是「某课程2.m4a」因为含单个字被误判成另一门课。

    本函数负责识别行内列表，返回真正的 list。
    """
    v = v.strip()
    # 行内列表：[a, b, c]
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        if not inner:
            return []
        out = []
        for part in inner.split(","):
            p = part.strip()
            if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
                p = p[1:-1]
            if p:
                out.append(p)
        return out
    return _unquote(v)


def _unquote(v):
    """去掉值两侧的引号，并**先剥离行尾注释**。

    ★ 实测踩过的 bug：courses.yaml 里写
        language: auto                 # ★ 含英文 TED 演讲，必须用 auto
    若不去注释，解析结果是整串 "auto   # ★ 含英文 TED..."，
    下游 `--language` 会收到非法值。
    （由测试套件里「language 取值合法」的用例捕获）
    """
    v = v.strip()
    # 带引号的值：以闭合引号为准，引号之后的注释一并丢弃
    if v[:1] in ("'", '"'):
        q = v[0]
        end = v.find(q, 1)
        return v[1:end] if end != -1 else v[1:]
    # 裸值：仅在「空白 + #」处切分，
    # 这样 URL 里的 # 或值内部的 # 不受影响
    m = re.search(r"\s+#", v)
    if m:
        v = v[:m.start()].strip()
    return v


def find_course(courses, cid):
    for c in courses:
        if c.get("id") == cid:
            return c
    return None


def build_system_prompt(root, course):
    """拼接系统提示词：base.md + 课程包（若指定）。

    返回 (prompt_text, 来源说明列表)。
    """
    sources = []
    parts = []

    base_path = os.path.join(root, "prompts", "base.md")
    if os.path.isfile(base_path):
        with io.open(base_path, encoding="utf-8") as fh:
            parts.append(fh.read().strip())
        sources.append(f"prompts/base.md")
    else:
        # 回退：使用代码内置提示词
        parts.append(SYSTEM_PROMPT)
        sources.append("内置提示词（prompts/base.md 不存在）")

    if course:
        rel = course.get("prompt")
        if rel:
            cp = os.path.join(root, rel)
            if os.path.isfile(cp):
                with io.open(cp, encoding="utf-8") as fh:
                    parts.append(fh.read().strip())
                sources.append(rel)
            else:
                parts.append(f"（警告：课程提示词文件不存在 {rel}）")
                sources.append(f"{rel} —— 文件缺失")

    return "\n\n---\n\n".join(parts), sources


def human(n):
    return f"{n:,}"


def estimate_tokens(text):
    """粗略估算 token：中文字符约 0.75 token/字，拉丁字符约 0.25 token/字。"""
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    other = len(text) - cjk
    return int(cjk * 0.75 + other * 0.25)


def yaml_escape(s):
    """YAML 标量安全化：含特殊字符时加引号。"""
    s = str(s)
    if not s:
        return '""'
    # 以特殊字符开头、或含 : # 等，需要引号
    if re.search(r'[:#\[\]{}",&*?|<>=!%@`]', s) or s[0] in "-? ":
        return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return s


def atomic_write_text(path, text, encoding="utf-8"):
    """原子写文本：先写同目录临时文件，成功后再 `os.replace`。

    ★ 为什么不能直接 `open(path, "w")`：整理一次要调几分钟的付费 API，
      如果写盘时崩溃/断电，会留下一个**看起来完整但内容截断**的笔记。
      下游只检查"文件存在"就会当成成品，比直接报错更危险。
      临时文件 + 原子替换保证：要么完整的旧文件，要么完整的新文件。
    """
    folder = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".note-", suffix=".tmp", dir=folder)
    fh = os.fdopen(fd, "w", encoding=encoding, newline="\n")
    try:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
        fh.close()
        fh = None
        os.replace(tmp, path)
    finally:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def build_frontmatter(course, sources, audio_meta=None, model=None, cost=None,
                      created=None, truncated=False):
    """生成 Markdown YAML 头（frontmatter）。

    ★ 为什么加这个（用户需求）
    ------------------------------------------------------------------
    笔记本身不知道自己属于哪门课。加了 YAML 头之后，在 Obsidian 里可以：
      · 按课程筛选     搜索 tag:#高等数学
      · 区分校内/校外  搜索 tag:#校内课
      · 按讲次排序     用「讲次」属性
      · 做汇总视图     Bases / Dataview 插件读 YAML 属性
    而且 YAML 是 Markdown 标准写法，**Obsidian 之外的任何工具也认**
    （VS Code、GitHub 都能正常渲染或忽略）。

    注意：Obsidian 的属性标签不能含空格，所以标签里去掉空格。
    """
    cid = course.get("id", "") if course else ""
    cname = course.get("name", "") if course else "未指定课程"
    cat = course.get("category", "") if course else ""
    cat_label = {"school": "校内课", "outside": "课外班"}.get(cat, "")

    # 讲次：从来源文件名里找「第N次」（中文数字或阿拉伯数字）
    lesson = ""
    if sources:
        base = os.path.splitext(os.path.basename(sources[0]))[0]
        m = re.search(r"第([0-9一二三四五六七八九十]+)次", base)
        if m:
            lesson = "第" + m.group(1) + "次"

    # 标签（Obsidian 里不能有空格）
    tags = [cname.replace(" ", "")]
    if cat_label:
        tags.append(cat_label)

    lines = ["---"]
    lines.append(f"课程: {yaml_escape(cname)}")
    lines.append("类型: 课堂笔记")
    if cid:
        lines.append(f"课程ID: {yaml_escape(cid)}")
    if cat_label:
        lines.append(f"分类: {yaml_escape(cat_label)}")
    lines.append("标签:")
    for t in tags:
        lines.append(f"  - {yaml_escape(t)}")
    if lesson:
        lines.append(f"讲次: {yaml_escape(lesson)}")
    if sources:
        srcs = [os.path.basename(s) for s in sources]
        if len(srcs) == 1:
            lines.append(f"来源: {yaml_escape(srcs[0])}")
        else:
            lines.append("来源:")
            for s in srcs:
                lines.append(f"  - {yaml_escape(s)}")
    if audio_meta:
        if audio_meta.get("duration"):
            lines.append(f"音频时长: {yaml_escape(audio_meta['duration'])}")
        if audio_meta.get("transcribe_time"):
            lines.append(f"转写耗时: {yaml_escape(audio_meta['transcribe_time'])}")
    if model:
        lines.append(f"生成模型: {yaml_escape(model)}")
    if created:
        lines.append(f"生成时间: {yaml_escape(created)}")
    if cost is not None:
        lines.append(f"本次成本元: {cost:.4f}")
    if truncated:
        # 模型因 max_tokens 被截断：这篇笔记是**不完整**的，明确标出来，
        # 免得日后翻笔记时把它当成讲完了。
        lines.append("截断: true")
    lines.append("---")
    return "\n".join(lines) + "\n\n"


def read_audio_meta(transcript_path):
    """从同名的 .json 里读音频时长/转写耗时，供 YAML 头使用。"""
    jp = os.path.splitext(transcript_path)[0] + ".json"
    if not os.path.isfile(jp):
        return {}
    try:
        with io.open(jp, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {}
    meta = {}
    sec = d.get("duration")
    if sec:
        h, rem = divmod(int(sec), 3600)
        m, s = divmod(rem, 60)
        meta["duration"] = f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
    el = d.get("transcribe_elapsed") or d.get("elapsed")
    if el:
        meta["transcribe_time"] = f"{int(el // 60)}:{int(el % 60):02d}"
    return meta


def build_timestamped_transcript(transcript_path, interval_sec=30):
    """从同名的 .json 里生成"带时间戳的转写稿"，供模型输出章节导航。

    ★ 为什么需要（2026-10-19）
    ------------------------------------------------------------------
    用户反馈豆包笔记里有「智能章节」（带时间戳的章节导航）很有用。
    我们的 .txt 没有时间戳，模型无法产出导航。
    而 .srt 的 token 是 .txt 的 2.3 倍（实测 21.7K → 50.8K），太浪费。

    本函数改为**稀疏插入时间戳**：每 interval_sec 秒插一个 [MM:SS] 标记。
    实测只增加约 30% token，却足以让模型定位每一节。

    若同名 .json 不存在，返回 None（调用方退回普通 .txt）。
    """
    jp = os.path.splitext(transcript_path)[0] + ".json"
    if not os.path.isfile(jp):
        return None
    try:
        with io.open(jp, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    segs = data.get("segments") or []
    if not segs:
        return None

    lines = []
    next_mark = 0.0
    for s in segs:
        text = (s.get("text") or "").strip()
        if not text:
            continue
        start = float(s.get("start") or 0)
        if start >= next_mark:
            h = int(start // 3600)
            m = int((start % 3600) // 60)
            sec = int(start % 60)
            stamp = f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"
            lines.append(f"[{stamp}]")
            next_mark = start + interval_sec
        lines.append(text)
    if not lines:
        return None
    return "\n".join(lines) + "\n"


def call_api(api_key, model, system, user, max_tokens, temperature,
             timeout=600, thinking=False, max_retries=3, api_url=None):
    """调用 DeepSeek 的 OpenAI 兼容接口（带自动重试）。

    ★ 为什么要重试（实测踩过）
    ------------------------------------------------------------------
    2 小时 15 分的录音（转写稿 31,402 字）产生长响应时，出现过：

        http.client.IncompleteRead: IncompleteRead(1 bytes read)

    原因：响应体在传输中被切断（长时间连接被中间设备断开）。
    这类中断是**瞬时的**，重试即可成功 —— 不该让用户手动重跑，
    尤其是转写已经花了 10 分钟、且调用是按 token 计费的。

    重试策略：指数退避（2s → 4s → 8s），只重试"可恢复"的错误：
      · IncompleteRead / 连接中断 / 超时 / 5xx —— 重试
      · 4xx（参数错、余额不足、密钥无效）—— 立即失败，重试无意义
    """
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    if not thinking:
        # 关闭思考模式：直接给结果，更快、输出更省。
        # 注意：思考模式默认是开启的（effort 默认 high），必须显式关闭。
        # 格式依据 api-docs.deepseek.com/zh-cn/guides/thinking_mode
        payload["thinking"] = {"type": "disabled"}
    else:
        payload["thinking"] = {"type": "enabled"}
        payload["reasoning_effort"] = "high"
        # 思考模式下 temperature 不生效（API 不报错但忽略）
        payload.pop("temperature", None)

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = api_url or API_URL

    last_err = None
    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            if not raw:
                raise http.client.IncompleteRead(b"")   # 空响应也当作可重试
            return json.loads(raw.decode("utf-8"))

        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:800]
            # 4xx 是客户端错误（参数/密钥/余额），重试无意义
            if 400 <= e.code < 500 and e.code != 429:
                raise RuntimeError(f"HTTP {e.code} {e.reason}\n{detail}") from None
            last_err = f"HTTP {e.code} {e.reason}"
            if attempt < max_retries:
                wait = 2 ** attempt
                print(f"  ⚠️ API 返回 {last_err}，{wait} 秒后重试"
                      f"（第 {attempt}/{max_retries} 次）...", flush=True)
                time.sleep(wait)
                continue
            raise RuntimeError(f"重试 {max_retries} 次仍失败: {last_err}\n{detail}") from None

        except (http.client.IncompleteRead, http.client.HTTPException,
                ConnectionResetError, TimeoutError, urllib.error.URLError,
                json.JSONDecodeError) as e:
            # 传输被切断 / 超时 / 响应不是完整 JSON —— 都是可重试的瞬时故障
            last_err = f"{type(e).__name__}: {e}"
            if attempt < max_retries:
                wait = 2 ** attempt
                print(f"  ⚠️ 响应被中断（{last_err}），{wait} 秒后重试"
                      f"（第 {attempt}/{max_retries} 次）...", flush=True)
                time.sleep(wait)
                continue
            raise RuntimeError(
                f"重试 {max_retries} 次仍失败: {last_err}\n"
                f"提示：本份转写稿较长，输出量大，连接容易被切断。"
                f"可稍后重试，或用 --max-tokens 限制输出规模。") from None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("transcript", nargs="+",
                    help="转写稿路径。给多个时，会把它们当作同一门课的连续录音"
                         "合并成一份笔记（适用于录音中断被分成多段的情况）")
    ap.add_argument("--out", default=None, help="笔记输出路径，默认自动命名")
    ap.add_argument("--api-key", default=None,
                    help="DeepSeek API Key；也可用环境变量 DEEPSEEK_API_KEY")
    ap.add_argument("--course", default=None,
                    help="课程 id（见 courses.yaml），会拼接该课程的专属提示词")
    ap.add_argument("--list-courses", action="store_true",
                    help="列出 courses.yaml 里注册的所有课程后退出")
    ap.add_argument("--show-prompt", action="store_true",
                    help="打印最终使用的系统提示词后退出（配合 --dry-run 调试）")
    ap.add_argument("--model", default=None,
                    help="模型名；默认取 .env 的 DEEPSEEK_MODEL，"
                         "再退回内置默认 %s" % DEFAULT_MODEL)
    ap.add_argument("--base-url", default=None,
                    help="API 基础地址；默认取 .env 的 DEEPSEEK_BASE_URL，"
                         "再退回 %s" % DEFAULT_BASE_URL)
    ap.add_argument("--max-tokens", type=int, default=32768,
                    help="输出上限。deepseek-flash 支持最大 384K。"
                         "2 小时课的完整笔记约需 20K–30K，故默认 32768")
    ap.add_argument("--temperature", type=float, default=0.3)
    ap.add_argument("--dry-run", action="store_true",
                    help="只估算用量并打印提示词，不调用 API")
    ap.add_argument("--thinking", action="store_true",
                    help="开启思考模式（更慢更贵，质量可能更好）")
    ap.add_argument("--gap", default=None,
                    help="多段录音之间的缺失说明，例如 \"2-3分钟\"。"
                         "仅在给出多个转写稿时有意义")
    ap.add_argument("--force", action="store_true",
                    help="覆盖已存在的笔记文件。默认**不覆盖**："
                         "笔记可能已被手工修改过，悄悄抹掉是不可接受的")
    ap.add_argument("--no-frontmatter", action="store_true",
                    help="不生成 YAML 头（默认会加：含课程/分类/标签/讲次等，"
                         "供 Obsidian 按课程筛选）")
    ap.add_argument("--no-timestamps", action="store_true",
                    help="不从同名 .json 注入时间戳（默认会注入，用于生成"
                         "「章节导航」；注入后输入 token 约增 30%%）")
    args = ap.parse_args()

    # ---- 课程注册表（先解析：里面的 defaults 也是配置来源之一）----
    root = find_project_root()
    courses_path = os.path.join(root, "courses.yaml")
    defaults, courses = parse_courses_yaml(courses_path)

    # ---- 定价表（内置默认 + 项目根 pricing.json 覆盖）----
    pricing, pricing_date = load_pricing(root)

    # ---- 配置解析（命令行 > .env > 环境变量 > courses.yaml defaults > 内置默认）----
    dotenv, dotenv_path = load_project_dotenv()
    model, model_source = resolve_setting(
        args.model, "DEEPSEEK_MODEL", dotenv, DEFAULT_MODEL,
        project_value=defaults.get("summary_model"))
    base_url, base_url_source = resolve_setting(
        args.base_url, "DEEPSEEK_BASE_URL", dotenv, DEFAULT_BASE_URL)
    api_url = base_url.rstrip("/") + "/chat/completions"
    api_key, key_source = resolve_api_key(args.api_key, dotenv, dotenv_path)

    if args.list_courses:
        log(f"课程注册表: {courses_path}")
        log(f"共 {len(courses)} 门课程")
        log("")
        for c in courses:
            lang = c.get("language", defaults.get("language", "zh"))
            mark = " [混语言 auto]" if lang == "auto" else ""
            log(f"  {c.get('id','?'):<16} {c.get('name','?')}{mark}")
            if c.get("note"):
                log(f"  {'':<16} └─ {c['note']}")
            rel = c.get("prompt")
            if rel:
                exists = os.path.isfile(os.path.join(root, rel))
                log(f"  {'':<16} └─ 提示词 {'✅' if exists else '❌ 缺失'} {rel}")
        log("")
        log("用法: --course <id>")
        return 0

    course = None
    if args.course:
        course = find_course(courses, args.course)
        if not course:
            log(f"❌ 未找到课程: {args.course}")
            log(f"   可用课程: {', '.join(c.get('id','?') for c in courses)}")
            log(f"   运行 --list-courses 查看详情")
            return 1

    system_prompt, prompt_sources = build_system_prompt(root, course)

    if args.show_prompt:
        log(f"最终系统提示词（来源: {' + '.join(prompt_sources)}）")
        log(f"总长度: {len(system_prompt):,} 字符")
        log("=" * 66)
        print(system_prompt)
        return 0

    # ---- 读取全部转写稿（支持多段合并）----
    paths = args.transcript
    for p in paths:
        if not os.path.isfile(p):
            log(f"转写稿不存在: {p}")
            return 1

    transcripts, names = [], []
    for p in paths:
        with io.open(p, encoding="utf-8") as fh:
            t = fh.read()
        if not t.strip():
            log(f"转写稿是空的: {p}")
            return 1

        # ★ 若无时间戳但有同名 .json，自动生成带时间戳版本
        #   （让「章节导航」对所有课程生效，而不只是转换过的豆包文稿）
        if not args.no_timestamps and not re.search(r"^\[\d{1,2}:\d{2}", t, re.M):
            ts = build_timestamped_transcript(p)
            if ts:
                t = ts
                log(f"已从同名 .json 注入时间戳（每 30 秒）：{os.path.basename(p)}")

        transcripts.append(t)
        names.append(os.path.basename(p))

    multi = len(transcripts) > 1
    total_chars = sum(len(t) for t in transcripts)

    # 缺失说明：各段之间（末段之后不需要）
    gap_notes = None
    if multi and args.gap:
        gap_notes = [args.gap] * (len(transcripts) - 1)

    # 默认输出路径。
    #
    # ★ 目录约定（2026-10-16 调整：转写稿搬出 data/，让 Obsidian 库干净）
    #   转写稿:  <项目>/transcripts/<课程data_dir>/xxx.txt   ← 中间产物，不入库
    #   笔记:    <项目>/data/<课程data_dir>/notes/xxx_笔记.md ← 成品，入库
    #
    #   兼容旧路径：若输入仍在 data/<课程>/transcript/ 下（未搬迁），
    #   则笔记写到同级的 notes/。
    if args.out:
        out = args.out
    else:
        in_dir = os.path.dirname(os.path.abspath(paths[0]))
        parent = os.path.dirname(in_dir)
        # 多段时用"课程目录名_合并"作为文件名，避免与单段混淆
        #
        # ★ 课程目录名怎么取？
        #   旧结构 data/<课程>/transcript/xxx.txt  → in_dir 是 "transcript"，
        #                                              课程名在 parent
        #   新结构 transcripts/<课程>/xxx.txt      → in_dir 就是课程目录本身
        #   （2026-10-19 修复：此前固定用 parent，导致新结构下变成
        #     "transcripts_合并"，而不是"高等数学_合并"）
        if multi:
            course_dir_name = (os.path.basename(parent)
                               if os.path.basename(in_dir) == "transcript"
                               else os.path.basename(in_dir))
            stem = course_dir_name + "_合并"
        else:
            stem = os.path.basename(paths[0]).rsplit(".", 1)[0]
            # 去掉来源文件名里的辅助后缀（如「某课程第一次_带时间戳.txt」
            # 应输出为「某课程第一次_笔记.md」，而不是「某课程第一次_带时间戳_笔记.md」）
            stem = re.sub(r"_(带时间戳|ts)$", "", stem)

        base_in = os.path.basename(in_dir)
        if base_in == "transcript" and os.path.isdir(parent):
            # 旧结构：data/<课程>/transcript/ → 同级 notes/
            out = os.path.join(parent, "notes", stem + "_笔记.md")
        elif (base_in not in ("", "notes") and os.path.isdir(parent)
              and os.path.basename(parent) == "transcripts"):
            # 新结构：transcripts/<课程>/ → data/<课程>/notes/
            out = os.path.join(root, "data", base_in, "notes",
                               stem + "_笔记.md")
        elif base_in == "notes":
            # 已经放在 notes/ 下，就地输出
            out = os.path.join(in_dir, stem + "_笔记.md")
        else:
            out = os.path.join(in_dir, stem + "_笔记.md")

    user_prompt = build_user_prompt(transcripts, names, gap_notes)
    in_tokens = estimate_tokens(user_prompt)
    sys_tokens = estimate_tokens(system_prompt)

    log("=" * 66)
    log("第二环：转写稿 → 课堂笔记")
    log("=" * 66)
    log(f"课程       : {course.get('name') if course else '（未指定，仅用基础提示词）'}")
    log(f"提示词来源 : {'  +  '.join(prompt_sources)}")
    if multi:
        log(f"模式       : ★ 多段合并（{len(transcripts)} 个片段当同一门课处理）")
        for i, (nm, t) in enumerate(zip(names, transcripts), 1):
            log(f"  片段 {i}     : {nm}  ({human(len(t))} 字符)")
        if args.gap:
            log(f"  段间缺失   : {args.gap}（已写入提示词）")
    else:
        log(f"输入文件   : {paths[0]}")
    log(f"字符数     : {human(total_chars)}")
    log(f"估算 token : 约 {human(in_tokens)}（系统提示词另有约 {human(sys_tokens)}）")
    log(f"模型       : {model}（来源：{model_source}）")
    log(f"API 地址   : {api_url}（来源：{base_url_source}）")
    log(f"思考模式   : {'开启' if args.thinking else '关闭'}")
    log(f"输出文件   : {out}")
    log("")

    if args.dry_run:
        log("[dry-run] 不调用 API。")
        log("")
        log("---- 将发送的系统提示词 ----")
        print(system_prompt)
        log("---- 用户提示词结构 ----")
        log(f"  长度 {human(len(user_prompt))} 字符")
        log("  末尾是 '========== 转写稿结束 =========='")
        log("")
        p = pricing.get(model, pricing[DEFAULT_MODEL])
        tier, tier_desc = price_tier()
        log(f"预计成本（**估算**，当前{tier_desc}，按未命中缓存计算）：")
        log(f"  价格表生效日期：{pricing_date}（官方调价后可用 pricing.json 覆盖）")
        cost_in = in_tokens / 1e6 * p["cache_miss"][tier]
        cost_out = args.max_tokens / 1e6 * p["output"][tier]
        log(f"  输入 {human(in_tokens)} tok × {p['cache_miss'][tier]} 元/M = {cost_in:.4f} 元")
        log(f"  输出上限 {human(args.max_tokens)} tok × {p['output'][tier]} 元/M = {cost_out:.4f} 元（实际通常远低于上限）")
        log(f"  合计上限约 {cost_in + cost_out:.4f} 元")
        if tier == "peak":
            log("  提示：现在是峰时。等 00:30 后跑，费用约为现在的一半。")
        return 0

    if not api_key:
        log("❌ 没有找到 API Key。三种提供方式（任选一种）：")
        log("")
        log("   1) 推荐：在项目根目录建 .env 文件，写入：")
        log("          DEEPSEEK_API_KEY=sk-你的key")
        log("      （.env 已被 .gitignore 排除，不会提交到仓库）")
        log("")
        log("   2) 环境变量（仅当前窗口有效，关掉即失效）：")
        log('          $env:DEEPSEEK_API_KEY = "sk-你的key"')
        log("")
        log("   3) 命令行参数（会留在命令行历史里，最不推荐）：")
        log('          --api-key "sk-你的key"')
        log("")
        log("   申请地址: https://platform.deepseek.com/api_keys")
        return 2

    log(f"API Key    : 已找到（来源：{key_source}）")
    log("             （key 本身不会被打印或写入任何文件）")
    log("")

    log("正在调用 API ...")
    t0 = time.time()
    try:
        resp = call_api(api_key, model, system_prompt, user_prompt,
                        args.max_tokens, args.temperature,
                        thinking=args.thinking, api_url=api_url)
    except RuntimeError as e:
        log(f"❌ 调用失败: {e}")
        return 3

    elapsed = time.time() - t0

    try:
        content = resp["choices"][0]["message"]["content"]
        # ★ 读 API 的权威字段，不做启发式猜测：finish_reason == "length"
        #   表示模型撞到了 max_tokens 上限，这篇笔记是**残缺**的。
        finish_reason = (resp["choices"][0].get("finish_reason") or "").strip().lower()
    except (KeyError, IndexError) as e:
        log(f"❌ 响应格式异常: {e}")
        log(json.dumps(resp, ensure_ascii=False)[:600])
        return 4

    truncated = (finish_reason == "length")

    usage = resp.get("usage", {}) or {}
    prompt_tok = usage.get("prompt_tokens", in_tokens)
    completion_tok = usage.get("completion_tokens", 0)
    cached_tok = (usage.get("prompt_cache_hit_tokens")
                  or usage.get("prompt_tokens_details", {}).get("cached_tokens")
                  or 0)
    miss_tok = max(0, prompt_tok - cached_tok)

    # ---- 成本核算（必须在写文件之前算，因为 YAML 头里要写进去）----
    p = pricing.get(model, pricing[DEFAULT_MODEL])
    tier, tier_desc = price_tier()
    cost = (cached_tok / 1e6 * p["cache_hit"][tier]
            + miss_tok / 1e6 * p["cache_miss"][tier]
            + completion_tok / 1e6 * p["output"][tier])

    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)

    # ★ 防静默覆盖：默认**不覆盖**已有笔记。
    #   笔记是给人看的最终产物，很可能被手工整理过；直接覆盖等于把那些修改抹掉，
    #   而且没有任何提示。要覆盖必须显式 --force（jobs.py 重跑任务时会带上）。
    if os.path.exists(out) and not getattr(args, "force", False):
        log("")
        log(f"❌ 目标笔记已存在，未覆盖：{out}")
        log("   原因：它可能已经被手工修改过。")
        log("   要覆盖请加 --force；或用 --out 指定另一个路径。")
        return 6

    # 生成 YAML 头（供 Obsidian 按课程/分类筛选；不影响其它工具）
    front = ""
    if not args.no_frontmatter:
        audio_meta = read_audio_meta(paths[0]) if paths else {}
        front = build_frontmatter(
            course, paths, audio_meta=audio_meta, model=model,
            cost=cost, created=time.strftime("%Y-%m-%d %H:%M"),
            truncated=truncated)

    # ★ 原子写：临时文件 + os.replace，中途崩掉不会留下半截笔记
    atomic_write_text(out, front + content.rstrip() + "\n")

    log("")
    log("=" * 66)
    log("完成")
    log("=" * 66)

    # 截断标记（finish_reason 已在解析响应时取到）
    # ★ 机器可读标记：jobs.py 会 grep 日志里的这一行来判定 partial 状态。
    #   格式固定，改动前先确认 jobs.py 的解析正则。
    if truncated:
        log("FINISH_REASON=length")

    log(f"耗时          : {elapsed:.1f} 秒")
    log(f"输入 token    : {human(prompt_tok)}（缓存命中 {human(cached_tok)}）")
    log(f"输出 token    : {human(completion_tok)}")
    log(f"结束原因      : {finish_reason or '未知'}"
        + ("   ← 因达到 max_tokens 而截断" if truncated else ""))
    log(f"输出字符数    : {human(len(content))}")
    log(f"压缩比        : {total_chars/max(1,len(content)):.2f} : 1")
    log(f"本次成本({tier_desc})：约 {cost:.4f} 元（**估算**，价格表 {pricing_date}）")

    if truncated:
        log("")
        log("!! 警告：本轮输出被 max_tokens 截断，笔记不完整 !!")
        log(f"!! 输出 token 恰好用满 {human(args.max_tokens)}")
        log("!! 处理办法：调大 --max-tokens 重跑，例如：")
        log(f"!!     --max-tokens {args.max_tokens * 2}")
        log("!! 注意 deepseek-flash 输出上限为 384K，通常调大一倍即可")
    log("")
    log(f"笔记已写入: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
