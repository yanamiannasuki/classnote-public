# Classnote Windows GPU 便携版打包方案（G2 路线实施稿）

编写时间：2026-12-31
状态：**用户已拍板 5 项决策，按 G2 路线实施**；本轮完成规划定稿、`build_addon.py` + 依赖锁、Web UI 本机探测/一键下载/卸载与 mock 回归测试；**本轮未下载 CUDA/cuDNN/PyTorch 大包、未产出实包**（实包项见 §8）。
基线：`b4bf471`（阶段 1：CPU/GPU 设备选择 + 本规划初稿，已快进合入 `hive/workbuddy-app`）。
参考：`docs/plans/gpu-device-selection-and-portable-plan.md`。

---

## 0. 用户已拍板的决策（2026-12-31，立即生效）

| # | 决策项 | 结论 |
| :--- | :--- | :--- |
| 1 | 包形态 | **G2**：CPU 主包保持 ~170MB、零 NVIDIA 二进制；GPU 运行库作为**可选 Addon** 单独分发（`Classnote-GPU-v0.x.y.zip`）。 |
| 2 | 获取方式 | **先探测本机**是否已有可用的 `cublas64_12.dll` + `cudnn64_9.dll`（复用 `jobs._cuda_dll_candidates()` / `_has_cuda_runtime()`）；没有时提供**网页一键联网下载**，安装到 `<portable>/runtime/cuda-lib/`。 |
| 3 | 默认设备 | **保持 `cpu`**：装好 Addon **不自动改写** `courses.yaml`，由用户在界面手动切换为 GPU。 |
| 4 | 合规 | **接受**在 GPU Addon 内随附 NVIDIA cuDNN 9 / cuBLAS 12 的版权声明与 EULA 流转条款（仅 object code、禁止逆向、免责）。CPU 主包继续零 NVIDIA 二进制。 |
| 5 | 硬件与命名 | **NVIDIA CUDA 12 + cuDNN 9**；产物与 Release 附件统一命名 **`Classnote-GPU-v0.x.y`**（`Classnote-GPU-v0.x.y.zip`，并附 `.sha256` 校验文件）。 |

实现位置（本轮）：
- `packaging/windows-gpu/build_addon.py`：按 `requirements.gpu.lock` 校验/获取 wheel，只提取 `nvidia/cublas/bin`、`nvidia/cudnn/bin` 的 DLL 与许可文本，产出 Addon zip + `.sha256`。
- `packaging/windows-gpu/requirements.gpu.lock`：仅锁定 `nvidia-cublas-cu12==12.9.2.10`、`nvidia-cudnn-cu12==9.29.0.40`（Windows wheel + SHA256）。
- `classnote-webui/gpu_addon.py`：本机探测、后台下载（进度/取消/重试）、SHA256 校验、安全解压（防穿越/链接）、磁盘空间检查、`addon-manifest.json`、一键卸载。
- `classnote-webui/server.py`：`GET /api/gpu/addon`、`POST /api/gpu/addon/{download,cancel,remove}`（写接口走 token + 同源校验）、启动时登记已安装 Addon。
- `classnote-webui/index.html`：「运行状态与 Whisper 模型」面板新增 GPU 运行包区块（先显示探测结果，有 N 卡缺运行库时显示下载/进度/取消/重试/移除）。

---

## 1. 阶段 1 已落地的能力（本设计的运行前提）

- `classnote-webui/jobs.py`
  - `_has_cuda_runtime()`：轻量检查 `cublas64_12.dll` 与 `cudnn64_9.dll` 是否同时可见，复用 `classnote/src/dll_paths.py` 的候选目录推导（`sys.prefix` / `sys.base_prefix` / `%LOCALAPPDATA%\Programs\Python\Python*\Lib\site-packages\torch\lib`、`TORCH_LIB`、`CLASSNOTE_CUDA_LIB_DIR`、`nvidia.cublas` / `nvidia.cudnn` 的 `bin` 目录）；**不 import torch、不初始化 GPU**。
  - `_portable_cpu_variant()`：`CLASSNOTE_PORTABLE_VARIANT=cpu` 或传统 `CLASSNOTE_CODE_ROOT` CPU 便携包显式禁用 GPU；`CLASSNOTE_PORTABLE_VARIANT=gpu` 允许 GPU 便携包继续探测。
  - `_device_unavailable_reason("cuda")`：依次判断 CPU 便携包 → 无可用 NVIDIA GPU（`nvidia-smi`）→ 无 CUDA/cuDNN 运行库，给出清晰中文原因。
  - `validate_device_choice()` 与 `/api/runtime` 返回 `configuredDevice`、`computeType`、`gpuAvailable`、`cudaRuntimeAvailable`、`gpuUnavailableReason`。
  - `/api/process`、`/api/standalone` 接收可选 `device`；不可用或非法返回 HTTP 400 中文原因、不入队，standalone 清理 `.cache/uploads/` 暂存；CPU 下 `float16` / `int8_float16` / `bfloat16` 自动回退 `int8`。
- `classnote-webui/index.html`
  - 侧栏 `#runtimeDeviceSel` 设置全局默认设备；`#view-process` 的 `#courseDevice` 与 `#view-standalone` 的 `#standaloneDevice` 为单任务设备（跟随默认 / CPU / GPU (CUDA)）。
  - `gpuUnavailableReason` 非空时禁用 GPU 选项并展示原因；切换同步 `#processDeviceNote`；请求体仅在明确选择时带 `device`。
- `classnote/src/dll_paths.py`：在 `import ctranslate2` 前按优先级找出同时含 `cublas64_12.dll` + `cudnn64_9.dll` 的目录（优先 `CLASSNOTE_CUDA_LIB_DIR` 指向的 Addon 目录），先 `os.add_dll_directory()` 注册，再用 `ctypes.CDLL(完整路径)` **预加载**这几个 DLL。实测只注册目录不够：ctranslate2 推理时按模块名 `LoadLibrary("cublas64_12.dll")` 会报 “Library cublas64_12.dll is not found or cannot be loaded”，预加载后 GPU 转写正常。
- CPU 便携包现状：`packaging/windows-cpu/build.py` 主动删除 `ctranslate2/cudnn64_9.dll`，`requirements.lock` 不含 `nvidia-cublas-cu12` / `nvidia-cudnn-cu12`；`bootstrap.py` 默认 `device: cpu`、`compute_type: int8`。

---

## 2. 路线对比：G1 独立 GPU 包 vs G2 CPU 主包 + GPU Addon

| 对比维度 | G1：独立 `Classnote-GPU` 便携包 | G2：CPU 主包 + 可选 GPU 运行包（Addon） |
| :--- | :--- | :--- |
| 交付形态 | 一个完整目录/zip，解压即用 | 现有 CPU 主包不变；有 N 卡用户另取 GPU Addon zip 导入 |
| 体积（估算，未实包核验） | 约 1.2–1.6 GB（主包 ~170 MB + cuBLAS 12 / cuDNN 9 运行库约 1.0–1.4 GB） | CPU 主包维持 ~170 MB；GPU Addon 约 800 MB–1 GB |
| 离线可用 | 解压即用（Whisper 模型仍需下载） | 需联网下载一次 Addon，或离线拷贝 zip 导入 |
| 合规（NVIDIA SLA） | 包内含 NVIDIA 二进制，须随包附 NVIDIA 版权声明、EULA 流转条款，禁止逆向、免责与 object-code-only 限制 | CPU 主包保持零 NVIDIA 二进制；仅 GPU Addon 单独承担 NVIDIA SLA 义务，主包合规面不变 |
| 维护成本 | 独立 `build.py` + `requirements.gpu.lock` + 独立 Release 附件与 GPL 源码归档 | 主包不变 + Addon 下载/哈希校验/导入/卸载逻辑 |
| 无 N 卡用户体验 | 下载大包后只能回退 CPU，浪费流量与磁盘 | 默认拿小包，GPU 按需安装 |
| 推荐度 | 适合追求「一个包全功能」的场景 | **推荐**：避免 CPU 用户背负 NVIDIA 二进制与体积，合规边界更清晰 |

> 体积与依赖大小为基于本机 `torch/lib` 中已观测 DLL 体量（`cublas64_12.dll` 约 108 MB、`cublasLt64_12.dll` 约 643 MB、`cudnn_ops64_9.dll` 约 100 MB、`cudnn_adv64_9.dll` 约 256 MB，见 `classnote/src/dll_paths.py` 注释）与规划书的粗估；实际数值必须在下一轮拉取锁定 wheel 并实包后回填，不得作为已核验数据对外发布。

---

## 3. GPU 依赖构成与估算

两种路线均**不引入 PyTorch**（避免数 GB 体积），仅保留 CTranslate2 GPU 推理所需的最小 NVIDIA 运行库：

1. `ctranslate2==4.8.3`（已在 CPU `requirements.lock` 中）：GPU 包下**保留** `cudnn64_9.dll`，不再执行 CPU `build.py` 中的删除步骤。
2. `nvidia-cublas-cu12`：提供 `cublas64_12.dll`、`cublasLt64_12.dll` 等，放到统一 DLL 目录。
3. `nvidia-cudnn-cu12`：提供 `cudnn64_9.dll` 及其 `cudnn_*64_9.dll` 依赖，放到同一或已注册 DLL 目录。
4. 版本锁定：新增 `packaging/windows-gpu/requirements.gpu.lock`（pip `--require-hashes`），仅记录 CPU `requirements.lock` + 上述 NVIDIA 包的增量；不修改 `packaging/windows-cpu/requirements.lock`。
5. DLL 目录注册：
   - G1：由 `bootstrap.py` 设置 `CLASSNOTE_CUDA_LIB_DIR` 指向包内运行库目录，`dll_paths.py` 候选列表已支持该变量；
   - G2：Addon 导入到 `<portable>/runtime/cuda-lib/`，同样通过 `CLASSNOTE_CUDA_LIB_DIR` 指向。
6. `_has_cuda_runtime()` 检查这两个关键 DLL 是否同时存在；缺失时前端灰显 GPU 选项，后端 400 拦截或执行期自动回退 CPU int8。

---

## 4. 默认配置与回退设计（按拍板决定：默认设备保持 CPU）

- **Addon 安装不改写 `userdata/courses.yaml`**：`courses.yaml` 的 `device` 保持 `cpu`、`compute_type` 保持 `int8`；用户需要 GPU 时在侧栏「转写设备」手动切到 `GPU (CUDA)`（`/api/settings/device`）。
- **Addon 生效方式**：安装到 `<portable>/runtime/cuda-lib/` 后，`gpu_addon.activate()` 仅补位设置 `CLASSNOTE_CUDA_LIB_DIR=<portable>/runtime/cuda-lib` 与 `CLASSNOTE_PORTABLE_VARIANT=gpu`（外部已显式设置则不覆盖），让 `jobs._has_cuda_runtime()` 与 `classnote/src/dll_paths.py` 能发现运行库；卸载时还原环境变量。
- **启动回退**：无 NVIDIA GPU 或 CUDA 运行库不完整时，`_device_unavailable_reason("cuda")` 给出中文原因，`/api/runtime` 的 `gpuUnavailableReason` 非空，前端禁用 GPU 选项；`_transcribe_device_and_compute()` 在任务执行前兜底切到 `cpu` + `int8` 并记录回退原因。
- **用户切换**：侧栏默认设备可切 CPU/GPU；两个任务视图可按本次任务单独选跟随默认/CPU/GPU；选 CPU 时 CUDA 专用精度自动回退 `int8`。
- **卸载**：`POST /api/gpu/addon/remove` 只删除 `<portable>/runtime/cuda-lib/`（目录内出现任何链接/联接则拒绝删除），不触碰 `app/`、`runtime/python`、`tools/` 与 `userdata/`；删除后 `_device_unavailable_reason("cuda")` 立即恢复「CPU 便携包」原因，`courses.yaml` 里即使残留 `device: cuda` 也由运行期回退逻辑安全降级为 CPU int8。
  - CPU 主包自身的 `uninstall.ps1` manifest 机制保持不变（只删程序文件，保留 `userdata/`）。

---

## 5. NVIDIA cuDNN 9 / cuBLAS 12 再分发合规清单（用户已拍板接受 Addon 内随附许可）

> 用户已拍板：接受在 GPU Addon 内随附 NVIDIA cuDNN 9 / cuBLAS 12 的版权声明与 EULA 流转条款。
> 本轮未拉取 NVIDIA wheel、未做实际核验，以下为构建/发布时必须逐项落实的清单：

- [ ] 仅再分发 object code（DLL），不分发 NVIDIA 头文件、源码、示例或文档中的受限内容。
- [ ] 随包附带 NVIDIA cuDNN 9 / cuBLAS 12 对应 EULA 与版权声明（`build_addon.py` 自动收集 wheel 内 `LICENSE/NOTICE/EULA/COPYING` 文本到 `licenses/<包名>/`），并在 `第三方组件说明.md` 中登记版本、来源 wheel 与 SHA256。
- [ ] 确认 EULA 允许向最终用户再分发（object-code-only、禁止逆向/反编译/反汇编、免责声明、商标限制等条款随包流转）。
- [ ] 确认 `ctranslate2` wheel 中的 `cudnn64_9.dll` 与 `nvidia-cudnn-cu12` 版本契约匹配，避免重复或混版分发。
- [ ] CPU 主包保持零 NVIDIA 二进制：`build.py` 的 `cudnn64_9.dll` 排除检查与 manifest 断言继续生效。
- [ ] GPL 义务不因 GPU 包变化而解除：FFmpeg / PyAV / libx264 / libx265 的对应源码归档或书面要约继续随 Release 提供。
- [ ] 最终对外发布前由用户/法务确认 NVIDIA 再分发许可适用性。

---

## 6. 已拍板决策（原待决策项已关闭）

原 §6 的 6 个待拍板问题已由 §0 结论关闭：
1. 路线：**G2**。
2. 分发：Addon 约 800 MB–1.4 GB（按锁定 wheel 实算：cublas 553 MB + cudnn 698 MB 压缩包，解压后更大），通过 Release 附件 + 页面一键联网下载获取；离线导入不在本轮范围。
3. 硬件：NVIDIA CUDA 12 + cuDNN 9（Turing/Ampere 及更新架构），旧卡降级说明沿用 Whisper 回退 CPU 的既有行为。
4. 默认设备：**保持 `cpu`**，装好 Addon 不自动改写 `courses.yaml`。
5. 命名：`Classnote-GPU-v0.x.y`（zip 与 Release 附件同名，附 `.sha256`）。
6. GPU 版 GPL 源码归档：不单独产出（主包与 Release 的 GPL 源码归档义务不变）。

---

## 7. 实机验收清单（下一轮构建后执行）

- [ ] 有 NVIDIA 显卡：`nvidia-smi` 可用、CUDA 运行库齐全，`/api/runtime` 的 `cudaRuntimeAvailable=true`、`gpuUnavailableReason=""`，GPU 选项可选。
- [ ] CUDA 实跑：`device=cuda` + `int8_float16` 完成一次真实转写，日志显示 `--device cuda --compute int8_float16`，无 DLL 加载失败。
- [ ] 无 NVIDIA 显卡：`/api/runtime` 返回明确中文原因，GPU 选项灰显；旧配置残留 `cuda` 时执行期自动回退 CPU int8。
- [ ] 有 N 卡但缺 `cudnn64_9.dll` / `cublas64_12.dll`：`cudaRuntimeAvailable=false`，`/api/process` 与 `/api/standalone` 传 `device=cuda` 均返回 400 中文原因且不留暂存。
- [ ] CPU 主包无 NVIDIA 二进制：`ctranslate2/cudnn64_9.dll` 不存在，manifest 断言通过。
- [ ] 设备切换：单任务设备与全局默认设备分别生效；CPU 下 CUDA 精度回退 int8。
- [ ] 卸载：只删除程序文件，完整保留 `userdata/`（课程、笔记、配置、API Key）。
- [ ] 合规与完整性：wheel SHA256 锁定、许可文本与 NVIDIA EULA 随包、无本机路径/密钥泄露。
- [ ] G2 Addon 流程（有 N 卡实机）：CPU 便携包里打开「运行状态与 Whisper 模型」→ GPU 运行包区块先显示本机探测结果 → 有 N 卡缺运行库时出现「下载 GPU 运行包」→ 进度条/取消/重试 → 成功后提示「已就绪，默认仍为 CPU，可在下方手动切换为 GPU」，`courses.yaml` 的 `device` 仍为 `cpu` → 手动切换 GPU 后 `device=cuda` 实跑成功。
- [ ] G2 本机已有运行库（系统 Python torch/lib 等）：状态显示「已在本机就绪（系统环境）」，不出现下载按钮。
- [ ] G2 卸载：点击「移除 GPU 运行包」后 `runtime/cuda-lib/` 消失，`userdata/` 与 CPU 主包完好，GPU 选项恢复不可用。
- [ ] Addon 校验：`Classnote-GPU-v0.1.0.zip.sha256` 随 Release 上传且与页面下载时的期望值一致；篡改 zip 后下载被拒绝并提示 SHA256 校验失败。

---

## 8. 待实包项（本轮未做，下一轮构建/发布时完成）

1. ~~实跑 `build_addon.py` 产出 `Classnote-GPU-v0.1.0.zip` + `.sha256`~~ 已完成（2026-12-31）：`D:\Dev\codex\Workplace_1\classnote-portable-build\Classnote-GPU-v0.1.0.zip`，1,248,354,430 字节，SHA256 `4609b17778ad6ca58a1c23f636a4861cef557f145366fea98ade30fb736e280a`，manifest 14 条；wheel 缓存在 `D:\Dev\classnote-gpu-build-cache\wheels`（未进 Git）。
2. 把 zip 与 `.sha256` 作为 GitHub Release `v0.1.0` 附件上传（命名 `Classnote-GPU-v0.1.0.zip` / `Classnote-GPU-v0.1.0.zip.sha256`）——`gpu_addon.py` 默认从这个地址下载并读取 `.sha256` 校验值；如发布地址变化，用 `CLASSNOTE_GPU_ADDON_URL` / `CLASSNOTE_GPU_ADDON_SHA256` 覆盖。**待用户确认后执行，本轮未上传。**
3. ~~`packaging/windows-cpu/build.py` 的 webui 打包清单需要补 `gpu_addon.py`~~ 已完成（main `1ef0451`）；重打 CPU 便携包命令见 `packaging/windows-cpu/构建说明.md`：
   `python packaging/windows-cpu/build.py --cache D:\Dev\classnote-portable-build-cache --output D:\Dev\codex\Workplace_1\classnote-portable-build\Classnote-CPU-v0.1.0-20261231`（需 Windows x64 + Python 3.14；输出目录必须不存在）。
4. 实包后在 `第三方组件说明.md` 登记 NVIDIA cuDNN 9 / cuBLAS 12 版本、wheel 来源与 SHA256、EULA 文本位置。
5. 有 N 卡实机执行 §7 的 G2 验收项并回填验收记录（2026-12-31 已在 RTX 5060 Laptop 上完成 GPU 转写实跑与真实 zip 安装/卸载端到端校验）。
