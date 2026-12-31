# Classnote Windows GPU 便携版打包方案（阶段 2 设计稿）

编写时间：2026-12-31
状态：**设计稿 / 待用户拍板**；本轮未下载 CUDA/cuDNN/PyTorch 大包、未构建 GPU 二进制包。
基线：`main` @ `9f3a391`，阶段 1 代码位于 `hive/workbuddy`。
参考：`docs/plans/gpu-device-selection-and-portable-plan.md`。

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
- `classnote/src/dll_paths.py`（只读复用）：在 `import ctranslate2` 前调用 `os.add_dll_directory()` 注册上述 DLL 目录。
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

## 4. 默认配置与回退设计

- `bootstrap.py`（GPU 版 / Addon 启用后）初始化 `userdata/courses.yaml`：
  - `device: cuda`
  - `compute_type: int8_float16`
  - `whisper_model: small`（沿用 CPU 版起点，显存充足时用户可在界面改大）
  - `CLASSNOTE_PORTABLE_VARIANT=gpu`，避免 `CLASSNOTE_CODE_ROOT` 被误判为 CPU 便携包而强制锁死 GPU。
- **启动回退**：无 NVIDIA GPU 或 CUDA 运行库不完整时，`_device_unavailable_reason("cuda")` 给出中文原因，`/api/runtime` 的 `gpuUnavailableReason` 非空，前端禁用 GPU 选项；`_transcribe_device_and_compute()` 在任务执行前兜底切到 `cpu` + `int8` 并记录回退原因。
- **用户切换**：侧栏默认设备可切 CPU/GPU；两个任务视图可按本次任务单独选跟随默认/CPU/GPU；选 CPU 时 CUDA 专用精度自动回退 `int8`。
- **卸载**：沿用 `uninstall.ps1` 的 manifest 机制——只删 manifest 列出的程序文件，完整保留 `userdata/`。
  - G1：GPU 运行库纳入同一 manifest；卸载后仅剩 `userdata/`。
  - G2：Addon 独立 manifest/独立卸载入口（或「移除 GPU 运行包」按钮），只删 Addon 目录与环境变量配置，不触碰 CPU 主包与 `userdata/`；若删除 Addon，`courses.yaml` 中的 `device: cuda` 由运行期回退逻辑安全降级为 CPU int8。

---

## 5. NVIDIA cuDNN 9 / cuBLAS 12 再分发合规清单

> 以下为实施前必须逐项核验的清单，**本轮未拉取 NVIDIA wheel、未做实际核验**，不声称已合规。

- [ ] 仅再分发 object code（DLL），不分发 NVIDIA 头文件、源码、示例或文档中的受限内容。
- [ ] 随包附带 NVIDIA cuDNN 9 / cuBLAS 12 对应 EULA 与版权声明，并在 `第三方组件说明.md` 中登记版本、来源 wheel 与 SHA256。
- [ ] 确认 EULA 允许向最终用户再分发（object-code-only、禁止逆向/反编译/反汇编、免责声明、商标限制等条款随包流转）。
- [ ] 确认 `ctranslate2` wheel 中的 `cudnn64_9.dll` 与 `nvidia-cudnn-cu12` 版本契约匹配，避免重复或混版分发。
- [ ] CPU 主包保持零 NVIDIA 二进制：`build.py` 的 `cudnn64_9.dll` 排除检查与 manifest 断言继续生效。
- [ ] GPL 义务不因 GPU 包变化而解除：FFmpeg / PyAV / libx264 / libx265 的对应源码归档或书面要约继续随 Release 提供。
- [ ] 最终对外发布前由用户/法务确认 NVIDIA 再分发许可适用性。

---

## 6. 下一轮待用户拍板的决策项

1. 路线选择：**G2（推荐，CPU 主包 + GPU Addon）** 还是 G1（独立 GPU 全量包）？
2. 体积与分发方式：是否接受 Addon 约 800 MB–1 GB / G1 约 1.2–1.6 GB；Addon 是否要求支持离线 zip 导入。
3. 硬件范围：仅 NVIDIA CUDA 12 + cuDNN 9（ Turing/Ampere 及更新架构）是否足够，是否需要旧卡降级说明。
4. 默认设备：GPU 版/Addon 装好后是否直接将 `courses.yaml` 默认切为 `cuda` + `int8_float16`（当前设计是的），还是保持 `cpu` 让用户手动切。
5. 版本与 Release 命名：`Classnote-GPU-v0.x.y` 或 `Classnote-GPU-Addon-v0.x.y`，以及与 CPU 主包版本绑定规则。
6. 是否需要同步产出 GPU 版 GPL 源码归档。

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
