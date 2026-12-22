# classnote

把**课堂录音**变成**可读的课堂笔记**。

```
录音 ──(本地 Whisper 转写)──▶ 逐字稿 ──(DeepSeek 整理)──▶ 课堂笔记
```

这是一个**本地优先**的工具：转写在你自己机器上跑（可选 GPU），
只有"整理成笔记"这一步会联网调用 DeepSeek API（**会产生费用**）。

---

## Windows CPU 便携版

仓库提供 [Windows x64 便携版构建说明](packaging/windows-cpu/构建说明.md)。便携包内置 Python、CPU 转写依赖和 FFmpeg，解压后双击「启动 Classnote.vbs」即可启动。首次使用需在网页中下载 Whisper 模型，CPU 转写速度取决于硬件。

课程、录音和笔记保存在包内 `userdata`。网页提供数据导出和停止服务入口，卸载辅助仅处理清单中未修改的程序文件。AI 总结可选，API Key 通过 Windows 当前用户 DPAPI 加密保存。

当前仓库包含构建脚本和锁定依赖清单，便携二进制需单独构建或从发布附件获取。发布前请核对 [第三方组件许可](packaging/windows-cpu/第三方组件说明.md)。

---

## 仓库结构

```
classnote/
├── classnote/          # 核心流水线（命令行）
│   ├── src/            # transcribe.py / summarize.py / watch_inbox.py …
│   ├── tests/          # pytest 套件
│   └── prompts/        # 整理提示词（通用 + 课程模板）
├── classnote-webui/    # 本地网页界面（可选）
│   ├── server.py       # 只监听 127.0.0.1 的本地服务
│   ├── jobs.py         # 后台任务流水线
│   ├── index.html      # 单文件前端
│   └── tests/          # pytest + Node 测试
├── README.md           # 本文件
└── .gitignore
```

两个子项目**可以分开用**：

- 只用命令行 → 看 [`classnote/README.md`](classnote/README.md)
- 想用网页界面 → 看 [`classnote-webui/README.md`](classnote-webui/README.md)

---

## 快速开始

需要 Python **3.10 ~ 3.14**（Windows）。

### 1. 准备环境

```powershell
cd classnote
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

> 如果**只**把已有逐字稿整理成笔记（不做转写），第二环是**零第三方依赖**的，
> 可以跳过上面这步。

### 2. 配置

```powershell
copy courses.example.yaml courses.yaml   # 课程表（模板里是虚构示例，改成你自己的）
copy .env.example .env                   # 填 DEEPSEEK_API_KEY
```

每门课建议再建一个提示词文件：把 `prompts/courses/_template.md`
复制成 `prompts/courses/<课程id>.md`（不建也能跑，只是少一点课程针对性）。

### 3. 用起来

**命令行**：

```powershell
.venv\Scripts\python.exe src\transcribe.py 录音.m4a --course demo-1
.venv\Scripts\python.exe src\summarize.py transcripts\示例课程一\录音.txt --course demo-1
```

**网页界面**：

```powershell
cd ..\classnote-webui
..\classnote\.venv\Scripts\python.exe server.py --root ..\classnote --port 8799 --open
```

或直接双击 `classnote-webui\启动笔记界面.cmd`。

---

## 隐私与安全边界

- **本地优先**：转写完全离线；只有"整理成笔记"会把你选中的逐字稿发给 DeepSeek。
- **网页服务只监听 loopback**（`127.0.0.1` / `localhost`），
  写接口还要求一次性令牌 + 同源校验，不是公网服务。
- **个人数据不进版本库**：`courses.yaml`、`.env`、`data/`、`transcripts/`、
  `audio/`、`logs/`、`models/` 全部被 `.gitignore` 排除。
- 本仓库**不含**任何真实课程、录音、笔记、密钥或个人信息。

处理新录音时，程序会写这些路径：

```
data/<课程>/notes/          笔记
transcripts/<课程>/         逐字稿
audio/<课程>/               归档的原始录音
.cache/                    归一化派生音频、上传副本
logs/                      运行日志
```

---

## 测试

```powershell
# 核心
cd classnote
.venv\Scripts\python.exe -m pytest

# Web UI
cd ..\classnote-webui
..\classnote\.venv\Scripts\python.exe -m pytest

# 前端 Markdown 安全行为（需要 Node，可选）
node --test classnote-webui/tests/markdown-security.test.mjs
```

测试全部使用 mock / 临时目录：**不调用真实 API、不跑真实 GPU 转写、不产生费用**。
需要真音频的用例默认跳过。

> 注意：测试**不覆盖**真实 GPU 推理、真实 API 请求或实际计费 ——
> 别把 mock 测试当成这些场景已经验证。

---

## 许可

本项目以 **MIT License** 授权，全文见根目录 [`LICENSE`](LICENSE)。
