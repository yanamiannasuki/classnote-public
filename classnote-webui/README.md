# classnote Web UI（v0.3）

给 classnote 套的本地网页界面。**浏览只读；处理新录音会真的跑流水线。**

## 怎么启动

**前提**：同仓库里的核心项目 `classnote/` 已经有了可用的 Python 环境。

首次使用先准备环境（只需一次）：

```powershell
cd classnote
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

> 只**浏览**已有笔记时，不装 faster-whisper 也能打开界面；
> 要**处理新录音**（转写）就必须装 `requirements.txt`。

启动界面：

**推荐：**双击本目录下的 `Launch-Classnote.vbs`。它会静默调用 `Launch-Classnote.ps1`，不弹出终端；要求先按上文准备好 Python 环境。服务就绪后会自动打开浏览器。

也可以直接双击 `启动笔记界面.cmd`，或执行下面的命令：

```powershell
cd classnote-webui
..\classnote\.venv\Scripts\python.exe server.py --root ..\classnote --port 8799 --open
```

参数：`--port 9000`、`--root D:\别的\路径`、`--open`（启动后尝试打开浏览器）。

**已经在跑时再双击，只会打开浏览器**，不会起第二个实例。启动器先探活（GET `/api/courses` 检查服务），避免 Windows 下同一端口可能被多个进程绑定时误启动第二个实例。

启动器输出日志写在 `classnote/logs/webui-launcher.out.log` 和 `classnote/logs/webui-launcher.err.log`。

> 开发过程中踩过的坑都整理在 **[踩坑记录.md](踩坑记录.md)**。

## 界面

```
┌──────────────┬────────────────────────────────────┬──────────────┐
│ classnote    │ 示例课程（很长很长的课程名） 9 门课… │ 本讲大纲      │
│ 课程         │ ────────────────────────────────── │ 一 课程目标   │
│  示例课程A  3│ 一 二 三 四 [汇报] 五 [汇报] 六 …   │    与结构…    │
│  示例课程B  7│ 这是笔记正文的第一段内容示例。        │ 二 核心概念   │
│  示例课程C  1│ 音频 2:14:12  转写 10:20  360 行     │    与推导…    │
│  …           │ （正文，宋体，44em ≈ 748px 宽）       │ 三 …         │
│ 工具         │                                     │              │
│ [处理新录音] │                                     │              │
│  单录音处理   │                                     │              │
│  课程任务     │                                     │              │
│  课程笔记回收站│                                    │              │
│  ＋ 新建课程  │                                     │              │
│  ＋ AI 与 API │                                     │              │
│  ＋ 运行状态  │                                     │              │
└──────────────┴────────────────────────────────────┴──────────────┘
```

* **左**：课程 + 篇数；下面是「工具」入口（处理新录音 / 单录音处理 / 课程任务 / 课程笔记回收站，后三项带条数）。点工具入口会把中栏切换成**整屏视图**，不再是常驻在笔记上方的区块；点任意课程或视图右上角「← 返回课程」回到笔记。
* **中**：课程视图下是讲次刻度尺（讲次是真序列，所以用刻度；当前那讲用荧光笔标出）+ 正文。工具视图（单录音处理 / 课程任务 / 回收站 / 处理新录音）占满中栏并隐藏右侧大纲。
* **右**：本讲大纲，滚动时高亮当前位置（仅课程视图显示）

### 调整笔记顺序与改标题

- **调整顺序**：讲次条默认按「讲次 → 类型（课堂笔记 → 小组汇报分析 → 考试重点汇总）→ 文件名」排序。要改顺序：**直接拖动讲次条上的刻度**，或在笔记标题右侧点「← 前移」/「后移 →」。顺序存 `data/<课程>/.note-order.json`；新生成的笔记默认排在最后，顺序文件缺失/损坏时自动回退默认排序。
- **改标题**：点笔记标题右侧「改标题」，直接改页面顶部显示的名字（= Markdown 正文第一个 `# ` 一级标题）后保存。只改这一行：frontmatter（「来源」等）、文件名、正文其它内容都不动；文件名不变，回收站/顺序/链接仍按文件名。
- `data/` 下以 `.` 开头的隐藏目录（如 Obsidian 的 `.obsidian`）不会出现在课程列表里。

### 快捷键

| 操作 | 效果 |
|---|---|
| `←` `→` | 翻讲次（仅课程视图生效；按当前显示顺序翻） |
| 拖动讲次 | 调整笔记显示顺序（仅课程视图） |
| 深链接 | `/#课程/文件名.md` 直接打开某一讲；工具视图 `/#/standalone`、`/#/tasks`、`/#/trash`、`/#/process`，刷新/前进后退都保持所在视图 |

## 处理新录音

点左侧「工具 → 处理新录音」，会在中栏打开独立的「处理新录音」视图。两种给文件的方式：

1. **粘贴路径** —— 不复制文件，直接对原文件处理
2. **拖进来** —— 先存到 `.cache/uploads/`，再处理

### 语言

下拉可选 `跟随课程 / 中文 / 自动 / 英文`。
默认「跟随课程」：读 `courses.yaml` 里每门课的 `language` 字段
（中英混排的课是 `auto`，因为里面插了英文材料；其余是 `zh`）。

> 中英混排的课**必须用 auto**，否则英文段会被硬解成"看起来通顺但全是幻觉"的中文。

### 五步流水线

```
probe → prepare → transcribe → clean → summarize
```

| 步 | 干什么 | 失败会怎样 |
|---|---|---|
| **probe** | `transcribe.py --probe` 量音量、时长、采样率 | 解析不出来就记"音量未知"，继续 |
| **prepare** | 音量 **< −30 dB** 才调 `preprocess.py --loudnorm` | 归一化失败**退回原文件**继续 |
| **transcribe** | faster-whisper，固定 `--vad off` | 失败即任务失败 |
| **clean** | 删掉「请不吝点赞…明镜与点点」这类幻觉，三种格式同步 | — |
| **summarize** | 调 API 整理成笔记 | 失败即任务失败 |

**为什么自动做体检**：以前每份录音都要先手工 `--probe` 看一眼、判断要不要归一化。
现在内化成第 0、1 步。实测一段 −41.6 dB 的音频：
自动判定 → 归一化 → 转写 → 出笔记，五步全通。

完成后页面会自动刷新左侧列表并跳到新笔记。

> 费用：一次约 **¥0.1**（2 小时课，空闲时段减半）。
> 日志：`<项目>\logs\webui-<job_id>.log`

### 单录音处理

左侧「工具 → 单录音处理」视图可独立处理一段录音，不需要选择课程，也不会写入课程笔记目录。任务归档在项目根目录 `.cache/standalone/<任务 ID>/`，包括原音频、转写稿、可选的 AI 总结和任务日志。任务从创建起保留 30 天，服务启动时自动清理；页面显示剩余天数，也可提前删除。

完成的课程任务和单录音任务可导出 ZIP 结果包，包含任务登记的笔记、转写、字幕和总结产物；默认不包含原始音频和技术日志。任务卡片也提供「查看技术日志」，仅展示该任务日志末尾最多 512 KiB，便于排查错误。界面会对常见的模型未下载、磁盘不足、文件占用、FFmpeg、API 认证/余额/限流和 CUDA 配置错误给出下一步建议，原始错误与技术细节仍保留在任务日志中。

AI 总结默认关闭。启用后会将转写文本发送到 DeepSeek，可能产生 API 费用；不开启时仍会生成 TXT、SRT、JSON 转写稿。单录音任务支持查看进度、下载产物、取消、失败后重试和删除。

### 课程任务管理

左侧「工具 → 课程任务」视图展示最近 50 条课程任务：状态、当前阶段、按阶段估算的近似进度、创建时间、最近更新时间、剩余保留天数，以及按状态可用的操作。

| 状态 | 可用操作 |
|---|---|
| 排队中 / 进行中 | 取消（已请求取消时显示「取消中…」并禁用） |
| 完成 | 下载产物 / 导出结果包 / 查看技术日志 / 删除 |
| 失败 / 已中断 | 重试 / 查看技术日志 / 删除 |
| 已取消 | 查看技术日志 / 删除 |

- **30 天保留期**：任务记录从创建起保留 30 天；服务启动时和访问任务列表（`GET /api/jobs`）时都会触发到期清理，页面显示剩余天数。
- **删除 / 到期清理的边界**：只会删除任务记录、该任务的专属日志 `logs/webui-<id>.log` 和临时工作目录 `.cache/audio/webui/<id>/`。**不会删除** `data/` 下的课程笔记、`transcripts/` 下的转写稿、`audio/` 下的原音频 —— 这些是正式产物，可能被手工编辑或被其它任务/笔记共享。
- **失败重试**：失败或重启后标为「已中断」的任务可重试；重试按原参数创建新任务，不会自动重跑。重启恢复不会把历史任务重新入队。
- **文件被占用**：删日志/临时目录遇到 Windows 文件锁时，记录会保留到下一轮清理再试，不会出现「卡片消失但文件还在」或误删。
- 进度是**阶段估算**（按 5 步流水线的位置粗算），不是精确百分比。

### 课程笔记回收站

笔记正文上方的「移入回收站」只移动 Markdown 文件。回收站列表在左侧「工具 → 课程笔记回收站」视图中。原音频和转写稿保留原路径，回收站默认保留 30 天；期间可以恢复笔记，恢复后不会再按原期限清理。用户选择立即永久删除或到期后，程序才会尝试一并删除精确关联的音频与转写文件。只按 Markdown frontmatter 的「来源」和对应课程目录关联；来源不明确、文件在回收站期间发生变化，或仍被其它笔记/回收站项目引用时，程序会保留该源文件。

### API Key 设置

左侧「AI 与 API 设置」可粘贴并保存 DeepSeek API Key。Web UI 使用 Windows 当前用户 DPAPI 加密，密文放在 `%LOCALAPPDATA%\classnote\`，不写入仓库、项目 `.env`、任务日志或接口响应；页面可以删除这份本机 Key。已有 `.env` / `DEEPSEEK_API_KEY` 仍可作为备用配置。

「测试连接」只向配置的 HTTPS API 地址发送 `GET /models`，校验认证并确认项目当前配置的模型 ID 在返回列表里；不发送录音或转写稿，不触发总结/计费请求。DeepSeek 的模型列表接口定义见[官方 API 文档](https://api-docs.deepseek.com/zh-cn/api/list-models/)。

### Whisper 模型与运行状态

左侧「运行状态与 Whisper 模型」显示系统内存、CPU 逻辑核心、NVIDIA 显存、项目盘可用空间和本机各预设模型是否完整下载。课程任务与单录音任务都可选择 tiny、base、small、medium、large-v3-turbo 或 large-v3；尚未下载的选项会禁用。系统按可读内存、显存和 `courses.yaml` 的 `defaults.device` 给出建议，不会自动下载或切换硬件模式。下载示例：

```powershell
.venv\Scripts\python.exe src\download_model.py --model small
```

开始转写前会按音频大小和磁盘剩余空间做保守预检；磁盘信息不可读时会在任务创建阶段给出错误。模型文件的显示容量是近似值。

## 新建课程

「工具」分组下面有个折叠的「新建课程」，填 id / 课程名 / 语言即可。
一次做完：建三个目录 → 复制课程提示词模板 → 往 `courses.yaml` 登记。

**已存在的 id 会被拒绝**，不会覆盖任何东西。
id 规则：小写字母开头，只用小写字母、数字、连字符，2–31 位。

## 接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/` | 页面 |
| GET | `/favicon.ico` | 图标（`icon.ico`） |
| GET | `/api/courses` | 课程 + 笔记清单（含 id、讲次号、音频时长、转写耗时） |
| GET | `/api/note?course=&file=` | 单篇笔记（YAML 头 + 正文） |
| GET | `/api/jobs` | 最近任务；可加 `?kind=course\|standalone&limit=N`；访问时触发到期清理 |
| GET | `/api/jobs/<id>` | 单任务状态（含 `createdAt` / `updatedAt` / `expiresAt` / `language` / `audioInfo` 等） |
| POST | `/api/process` | 提交处理 `{path, courseId, language?}` |
| POST | `/api/courses` | 新建课程 `{id, name, dataDir, language, category}` |
| POST | `/api/upload` | 上传音频（body 是字节，文件名放 `X-Filename` 头） |
| POST | `/api/jobs/<id>/cancel` | 取消 |
| GET | `/api/standalone` | 独立录音任务清单 |
| POST | `/api/standalone` | 提交独立录音 `{path, language, aiSummary}` |
| GET | `/api/jobs/<id>/download?file=transcript` | 下载任务产物（仅允许任务登记的文件类型） |
| POST | `/api/jobs/<id>/retry` | 重试失败/中断任务 |
| POST | `/api/jobs/<id>/delete` | 删除已结束的任务记录及**专属**产物（单录音：任务目录；课程任务：日志+临时目录；绝不删笔记/原音频/转写稿） |
| GET | `/api/trash` | 课程笔记回收站清单（访问时清理到期项目） |
| POST | `/api/notes/trash` | 移入课程笔记 `{course, file}`，只移动 Markdown |
| POST | `/api/notes/rename` | 改笔记标题 `{course, file, title}`（只改正文第一个 H1，≤200 字符） |
| POST | `/api/notes/reorder` | 保存课程笔记顺序 `{course, files}`（写 `data/<课程>/.note-order.json`；未列出的新笔记追加到末尾） |
| POST | `/api/trash/<id>/restore` | 恢复 Markdown 并取消到期删除 |
| POST | `/api/trash/<id>/delete` | 立即永久删除笔记及安全确认的关联源文件 |
| GET | `/api/settings` | API Key 配置状态（不返回 Key）与当前模型 |
| POST | `/api/settings/api-key` | DPAPI 加密保存 `{apiKey}` |
| POST | `/api/settings/api-key/delete` | 删除当前用户本机保存的 Key |
| POST | `/api/settings/test-connection` | `GET /models` 认证及模型可用性检查 |
| GET | `/api/runtime` | 运行硬件、模型下载状态、推荐模型与磁盘剩余空间 |
| GET | `/api/jobs/<id>/log` | 读取任务日志末尾最多 512 KiB |
| GET | `/api/jobs/<id>/export` | 下载不含原音频和日志的任务结果 ZIP |

> ⚠️ **测接口别用 PowerShell 5.1 的 `Invoke-WebRequest`** ——
> 它会把 UTF-8 中文 body 编码坏，服务端收到非法 JSON 回 400，看起来像接口坏了。
> 用 `curl.exe` 或不带中文的 body。

## 图标与快捷方式

需要桌面快捷方式时，可将目标设为 `%SystemRoot%\System32\wscript.exe`，参数为 `//B //Nologo "<本目录>\Launch-Classnote.vbs"`；原 `.cmd` 保留作备用。图标取自
`%APPDATA%\classnote\icon.ico`。

图标是 `make_icon.py` 画的（墨色圆角方块 + 纸色内页 + 一道倾斜半透明的荧光笔），
改了配色或形状就重跑它，会同时更新本地 `icon.ico` 和 APPDATA 里那份。

### 两个踩过的坑

1. **`.ico` 必须用 32 位 BMP 条目，不能用 PNG 压缩条目。**
   这个 Pillow 版本 `save(format="ICO")` 会把各尺寸都写成 PNG（整个文件才 11 KB，
   而 BMP 应该在 90 KB 以上），部分 Windows Shell 不认，快捷方式显示成空白页。
   `make_icon.py` 里的 `write_ico_bmp()` 是自己写的 ICO 容器，确保每档都是 BMP。

2. **图标文件要放短路径。**
   同一个 `.ico`：
   - `...\some\deep\nested\folder\structure\project\assets\classnote.ico`（92 字符）→ **空白页**
   - `C:\Users\<你的用户名>\AppData\Roaming\classnote\icon.ico`（50 字符）→ **正常**

   换用 .NET 生成的 ico 也一样，所以不是文件格式问题，是路径长度。
   脚本会自动往 APPDATA 写一份供快捷方式使用。

3. **改完图标要刷缓存**：`ie4uinit.exe -ClearIconCache`；
   实在不生效就重启 explorer。

## 实现上的决定

1. **运行时零第三方依赖**。服务端只用标准库，前端一个 HTML 文件。和项目第二环"零依赖"一致。
   （**开发侧不算**：生成 PPT 要 `python-pptx` + `Pillow`，生成图标要 `Pillow`，
   测试要 `pytest`；前端行为测试用 Node 自带的 `node:test`，不需要 npm 装包。
   这些都在项目根的 `requirements-dev.txt` 里。）
2. **防目录穿越**。`read_note` 只接受 `data/<课程>/notes/<纯文件名>.md`，含 `/` `\` `..` 一律 400。
3. **Markdown 自己渲染**。约 120 行的极简渲染器，支持标题/段落/列表/引用/表格/代码。
4. **字体**：正文宋体系，界面黑体系。刻意避开"默认全用无衬线"。
5. **讲次排序**：解析 YAML 的 `讲次` 或文件名里的中文数字，汇报分析归到所属讲次之后。
6. **归一化文件保留原文件名**（只换目录）。因为 `transcribe.py` 用输入文件 stem 给产物命名，
   加了 `_norm` 后缀会让产物名和预期对不上，转写会被误判"缺少产物"。
7. **上传不走 multipart**：文件字节直接进 body，文件名放自定义头，省掉一个 multipart 解析器。
8. **子进程输出走文件重定向，不用管道**（本环境对匿名管道有限制），且设 `PYTHONIOENCODING=utf-8`
   （脚本会打印 emoji，GBK 会崩）。
9. **启动器 `.cmd` 纯 ASCII**。cmd.exe 用控制台代码页解析批处理，UTF-8 中文会把引号和变量吃掉导致脚本崩掉；中文提示交给 Python 打印。
10. **启动器 `.vbs` 也保持 ASCII 且不带 BOM**。Windows Script Host 会把 UTF-8 BOM 当成非法字符，在脚本第一行直接退出。

## 文件

```
classnote-webui/
├── server.py            HTTP 服务 + 数据读取 + 新建课程
├── jobs.py              后台任务：probe/prepare/transcribe/clean/summarize
├── index.html           单文件前端
├── make_icon.py         生成图标（改了配色/形状后重跑）
├── icon.ico             快捷方式图标（16–256 七档）
├── favicon.png          网页 favicon
├── Launch-Classnote.vbs  无控制台启动器入口
├── Launch-Classnote.ps1  服务探活与后台启动
├── 启动笔记界面.cmd      控制台备用启动器
└── README.md
```

## 还没做

- [ ] 跨课程搜索
- [ ] 转写稿与笔记左右对照（srt 有时间戳，能联动）
- [ ] 深色模式
- [ ] 任务队列限流（现在能连投多个，但 GPU 只有一个，实际会排队打架）

## 在界面下载 Whisper 模型

打开侧栏「运行状态与 Whisper 模型」，点击推荐模型或某个模型的下载按钮。
处理新录音和单录音页面的「下载模型」按钮也会打开此处。下载在后台执行，
页面显示已写入大小和估算进度。取消后可重试，下载工具会复用已有缓存。
完成后模型选项会自动刷新。下载需要网络、足够磁盘空间及项目的 Python 转写依赖。
同一时间只下载一个模型。服务重启后如下载被中断，可重新点击下载继续。
原有 `src/download_model.py --model <模型名>` 命令仍可使用。

模型列表中的「删除模型」会先要求确认。正在下载、排队或运行中使用的模型不能删除。
删除会移除该模型目录，之后可重新下载。
