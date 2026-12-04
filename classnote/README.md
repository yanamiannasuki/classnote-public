# classnote

把**课堂录音**变成**可读的课堂笔记**：本地转写（Whisper）→ 大模型整理（DeepSeek）。

两环之间是解耦的：**第二环不依赖第一环**，你也可以只拿现成的逐字稿来整理。

---

## 两环流程

```
音频文件
  │  ① 第一环：本地转写（faster-whisper，可用 GPU）
  ▼
transcripts/<课程>/xxx.txt / .srt / .json     逐字稿（带时间戳）
  │  ② 第二环：调用 DeepSeek 整理成课堂笔记
  ▼
data/<课程>/notes/xxx.md                      笔记（YAML 头 + 正文）
```

| | 第一环 `src/transcribe.py` | 第二环 `src/summarize.py` |
|---|---|---|
| 做什么 | 语音 → 逐字稿 | 逐字稿 → 笔记 |
| 依赖 | `requirements.txt`（faster-whisper 等） | **零第三方依赖**（纯标准库） |
| 是否联网 | 否（模型本地） | **是**（调用 DeepSeek API，**会产生费用**） |
| 是否用 GPU | 可选（`--device cuda` / `cpu`） | 否 |

---

## 安装

需要 **Python 3.10 ~ 3.14**（实测 3.14.7 / Windows x64）。

### 只做第二环（整理已有逐字稿）

**不用装任何第三方包**，Python 标准库即可。

### 做第一环（转写音频）

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

也可以直接跑仓库自带的脚本（会创建虚拟环境并装依赖）：

```powershell
powershell -ExecutionPolicy Bypass -File setup_env.ps1
```

> **GPU 用户注意**：`ctranslate2` 的 wheel 自带 cuDNN，但**不含 cuBLAS**。
> 缺 cuBLAS 会报 `Library cublas64_12.dll is not found`。
> 详见 `src/setup_cuda_dlls.py` 与 `requirements.txt` 里的说明。
> 没有 NVIDIA 显卡就用 `--device cpu`（慢但结果正确）。

### 开发 / 测试依赖

```powershell
pip install -r requirements-dev.txt      # pytest + 生成素材用的 python-pptx / Pillow
```

---

## 配置

### 配置文件

1. 复制课程表模板：

   ```powershell
   copy courses.example.yaml courses.yaml
   ```

2. 编辑 `courses.yaml`，按自己的课表填 `courses:` 列表（字段说明见文件头注释）。
   模板里的三门课**完全是虚构示例**。

3. 每门课建一个提示词文件：从 `prompts/courses/_template.md` 复制成
   `prompts/courses/<课程id>.md`。
   没建也不会崩 —— 会警告一句，然后按通用提示词继续。

### 密钥与模型

复制 `.env.example` 为 `.env`，填自己的 DeepSeek API Key：

```dotenv
DEEPSEEK_API_KEY=你的密钥
```

`.env` 与 `courses.yaml` 都**不会**进版本库（见 `.gitignore`）。

Web UI 也提供 API Key 输入、加密保存和删除；UI 保存的当前 Windows 用户密钥优先于 `.env` 和环境变量。页面不会回显密钥明文。

Whisper 模型保存在本地 `models/`，不会自动下载。可选模型包括 tiny、base、small、medium、large-v3-turbo 和 large-v3；下载示例：

```powershell
.venv\Scripts\python.exe src\download_model.py --model small
```

Web UI 会显示已下载模型、本机内存/显卡与项目磁盘空间，并给出模型建议。模型文件大小是近似值；CPU/GPU 实际速度与内存需求会随设备和录音变化。OpenAI Whisper 提供各模型相对速度与参考显存需求，详见[官方模型说明](https://github.com/openai/whisper#available-models-and-languages)。

### 配置优先级

同一个设置，从高到低：

```
命令行参数  >  Web UI 本机密钥（仅 Key）  >  .env  >  环境变量  >  courses.yaml defaults  >  内置默认值
```

（`.env` 与同名环境变量同时存在时，`.env` 优先。）

### 定价

`pricing.example.json` 是定价覆盖模板：官方调价后复制成 `pricing.json`
（同样不进版本库）即可覆盖内置价格，不用改代码。
所有费用都是**估算值**，以官方账单为准。

---

## 常用命令

### 转写一节课

```powershell
.venv\Scripts\python.exe src\transcribe.py 录音.m4a --course demo-1
```

- `--device cpu` 无显卡时使用；`--language auto` 支持中英混排
- 产物：`transcripts/<课程>/<文件名>.txt` / `.srt` / `.json`
- 只想看音频信息、不做转写：加 `--probe`

### 整理成笔记

```powershell
.venv\Scripts\python.exe src\summarize.py transcripts\示例课程一\录音.txt --course demo-1
```

- 默认**不覆盖**已有笔记（要覆盖加 `--force`）
- 只想看提示词和预计成本、不真的调用：`--dry-run`
- 列出已注册课程：`--list-courses`

### 收件箱批处理

把录音丢进 `inbox/`，自动转写 + 整理：

```powershell
.venv\Scripts\python.exe src\watch_inbox.py --once
```

- `--dry-run` 只看会做什么
- `--keep-inbox` 处理后保留 inbox 里的原文件（默认会归档到 `audio/<课程>/`）
- **同一份音频不会被重复删除**：按内容哈希判断，内容不同的会另存一份

---

## 数据放在哪

| 路径 | 内容 | 是否进版本库 |
|---|---|---|
| `data/<课程>/notes/` | 笔记（最终产物） | 否 |
| `transcripts/<课程>/` | 逐字稿 | 否 |
| `audio/<课程>/` | 归档的原始录音 | 否 |
| `inbox/` | 待处理录音 | 否 |
| `logs/` | 运行日志 | 否 |
| `.cache/` | 归一化派生音频等缓存 | 否 |
| `models/` | Whisper 模型（约 3 GB） | 否 |
| `courses.yaml` / `.env` / `pricing.json` | 个人配置 | 否 |

这些目录在第一次运行时自动创建。

---

## 隐私与边界

- **`.env`、`courses.yaml`、`data/`、`audio/`、`transcripts/`、`logs/` 一律不进版本库**，
  `.gitignore` 已覆盖。
- 第一环**完全离线**；只有第二环会把逐字稿发给 DeepSeek，**会产生费用**。
- 本仓库不含任何真实课程数据、录音、笔记或密钥。

---

## 测试

```powershell
.venv\Scripts\python.exe -m pytest
```

- 测试全部使用 mock / 临时目录：**不调用真实 API、不跑真实 GPU 转写、不产生费用**。
- 需要真音频的用例标了 `needs_audio`，默认跳过。
- 测试**不覆盖**真实 GPU 推理、真实 API 请求与实际计费 —— 别把 mock 测试当成这些场景已验证。

---

## 目录结构

```
src/
  transcribe.py      音频 → 逐字稿（faster-whisper）
  summarize.py       逐字稿 → 笔记（DeepSeek，零依赖）
  watch_inbox.py     收件箱批处理
  preprocess.py      音频预处理（音量归一化等，需系统 FFmpeg）
  download_model.py  下载 Whisper 模型到 models/
  setup_cuda_dlls.py 从已装的 PyTorch 复用 cuBLAS/cuDNN
  check_env.py       环境自检
  convert_doubao.py  把豆包导出的逐字稿转成本项目格式
  scan_lang.py       扫描逐字稿语言分布
prompts/
  base.md            通用整理规则
  courses/_template.md  课程提示词模板
tests/               pytest 套件
```

---

## 配套的 Web 界面

另有一个本地浏览/处理界面，见兄弟目录 `classnote-webui/`。
它不是必需的：不用界面也可以纯命令行跑完整流程。
