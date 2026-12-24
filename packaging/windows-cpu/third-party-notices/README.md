# Third-party notices

本目录随 Windows CPU 便携包分发，位于包内 `runtime/third-party-notices/`。
它补充 wheel 或 embeddable 运行时自身没有携带、但二进制分发仍需提供的许可文本和通知。
组件自身已经携带的许可（例如 `tools/ffmpeg/LICENSE`、`runtime/python/LICENSE.txt`、
`onnxruntime/ThirdPartyNotices.txt` 和 `*.dist-info` 内的许可文件）继续保留在原位置。

## 文件与来源

以下文件于 2026-12-24 从上游项目或对应发行包中取得；许可义务由各上游项目确定。

| 文件 | 组件 | 许可 | 来源 |
|---|---|---|---|
| `ctranslate2-LICENSE.txt` | CTranslate2 4.8.3 | MIT | <https://github.com/OpenNMT/CTranslate2/blob/v4.8.3/LICENSE> |
| `flatbuffers-LICENSE.txt` | FlatBuffers 25.12.19 | Apache-2.0 | <https://github.com/google/flatbuffers/blob/v25.12.19/LICENSE> |
| `tokenizers-LICENSE.txt` | tokenizers 0.23.3 | Apache-2.0 | <https://github.com/huggingface/tokenizers/blob/v0.23.3/LICENSE> |
| `OpenSSL-LICENSE.txt` | OpenSSL 3.5.7（CPython 的 `libcrypto-3.dll` / `libssl-3.dll`） | Apache-2.0 | <https://github.com/openssl/openssl/blob/openssl-3.5.7/LICENSE.txt> |
| `Intel-Simplified-Software-License-2022-10.txt` | Intel OpenMP Runtime 2025.3.0.640（`libiomp5md.dll`）；也适用于可能静态链接的 Intel oneMKL 部分 | Intel Simplified Software License (Version October 2022) | `intelopenmp.redist.win` 2025.3.0.640 NuGet 包的 `license.txt`；许可说明见 <https://www.intel.com/content/www/us/en/developer/articles/license/end-user-license-agreement.html> |
| `Intel-OpenMP-third-party-programs.txt` | Intel OpenMP Runtime 2025.3.0.640 | 第三方通知（随 Intel 包提供） | 同一 NuGet 包的 `share/doc/compiler/licensing/openmp/third-party-programs.txt` |
| `x264-COPYING.txt` | x264（`libx264-165-*.dll`） | GPL-2.0-or-later | <https://code.videolan.org/videolan/x264> |
| `x265-COPYING.txt` | x265（`libx265-*.dll`） | GPL-2.0-or-later | <https://github.com/videolan/x265> |
| `GPL-2.0.txt` | 标准 GNU GPL v2 文本 | GPL-2.0 | 取自 x264 `COPYING`；x265 `COPYING` 另有商业许可说明；标准文本亦见 <https://www.gnu.org/licenses/old-licenses/gpl-2.0.txt> |
| `GPL-3.0.txt` | FFmpeg 9.0.2 essentials 的 GPLv3 文本 | GPL-3.0-or-later | 取自 `ffmpeg-9.0.2-essentials_build.zip` 的 `LICENSE`（与 GNU GPLv3 标准文本一致） |
| `LGPL-3.0.txt` | FFmpeg 库及依赖（`av.libs` 中的 `libav*` 等） | LGPL-3.0-or-later | <https://github.com/FFmpeg/FFmpeg/blob/master/COPYING.LGPLv3> |
| `LGPL-2.1.txt` | libiconv | LGPL-2.1-or-later | <https://www.gnu.org/licenses/old-licenses/lgpl-2.1.txt> |
| `GCC-Runtime-Library-Exception-3.1.txt` | `libgcc_s_seh-1.dll`、`libstdc++-6.dll`（GPLv3+ 的运行时例外） | GCC Runtime Library Exception 3.1 | <https://github.com/gcc-mirror/gcc/blob/master/COPYING.RUNTIME> |
| `libtommath-LICENSE.txt` | LibTomMath（CPython 的 `libtommath.dll`） | Public Domain / Unlicense | <https://github.com/libtom/libtommath/blob/develop/LICENSE> |
| `libffi-LICENSE.txt` | libffi（CPython 的 `libffi-8.dll`） | MIT | <https://github.com/libffi/libffi/blob/master/LICENSE> |

Intel OpenMP 包内 `libiomp5md.dll` 的 SHA-256 为
`982233366b0afcda1e0f55a0b134097e35b779613f54ddb69e685e6cd06b755f`，与 CTranslate2 4.8.3
wheel 中的同名文件一致。该 DLL 未经修改，按 Intel Simplified Software License (Version October 2022)
再分发；Intel 包自带的 `third-party-programs.txt` 一并附上。

## 组件对应关系与说明

### CPython 3.14.7 embeddable x64

- Python 本体及自带扩展的许可见包内 `runtime/python/LICENSE.txt`（PSF License）。
- 随附的 OpenSSL 3.5.7 `libcrypto-3.dll` / `libssl-3.dll` 使用 Apache-2.0，见 `OpenSSL-LICENSE.txt`。
- `sqlite3.dll`（SQLite 3.50.4）为 Public Domain。
- `libffi-8.dll` 使用 MIT 许可，`libtommath.dll` 使用 Public Domain / Unlicense 许可，分别见对应文件。
- `vcruntime140.dll` / `vcruntime140_1.dll`（Microsoft Visual C++ Runtime 14.51.36247.0）按
  Microsoft Visual Studio 可再分发包条款随附；请以 Microsoft 的许可条款为准。
- 其余内建扩展模块（`_ssl.pyd`、`_sqlite3.pyd` 等）属于 CPython 发行包的一部分；原发布包只带
  `LICENSE.txt`，本目录补充了 OpenSSL、libffi、LibTomMath 等独立第三方文本。

### FFmpeg 9.0.2 essentials（gyan.dev）

- 二进制：`tools/ffmpeg/ffmpeg.exe`、`tools/ffmpeg/ffprobe.exe`。
- 许可：GPL v3（构建配置含 `--enable-gpl --enable-version3 --enable-libx264 --enable-libx265` 等）；
  文本与构建配置分别位于 `tools/ffmpeg/LICENSE`、`tools/ffmpeg/README.txt`。
- 上游对应源码 commit 为 `946fcce07b`（见 `tools/ffmpeg/README.txt` 的 Source Code 行）。

### PyAV 19.0.2

- PyAV 自身为 BSD-3-Clause，许可文件位于
  `runtime/python/Lib/site-packages/av-19.0.2.dist-info/licenses/`。
- wheel 内的 `av.libs/` 实际打包了 FFmpeg 9.0.2 共享库及其依赖。其 FFmpeg 构建配置包含
  `--enable-version3 --enable-libx264 --enable-libx265`，未设置 `--enable-gpl` 或
  `--enable-nonfree`；`libav*` 库自报 LGPL-3.0-or-later，但 `libx264` / `libx265` 为
  GPL-2.0-or-later，因此整个分发仍需履行 GPL 与 LGPL 义务。
- `av.libs/` 中 DLL 的许可归类如下（以各上游项目为准）：
  - `avcodec-*.dll`、`avdevice-*.dll`、`avfilter-*.dll`、`avformat-*.dll`、`avutil-*.dll`、
    `swresample-*.dll`、`swscale-*.dll`：FFmpeg 9.0.2，LGPL-3.0-or-later；
  - `libx264-*.dll`、`libx265-*.dll`：GPL-2.0-or-later；
  - `libiconv-*.dll`：LGPL-2.1-or-later；
  - `libgcc_s_seh-1-*.dll`、`libstdc++-6-*.dll`：GPL-3.0-or-later WITH GCC Runtime Library
    Exception 3.1；
  - `libSvtAv1Enc-*.dll`、`libdav1d-*.dll`、`libvmaf-*.dll`：BSD-2-Clause；
  - `libvpx-*.dll`、`libwebp-*.dll`、`libwebpmux-*.dll`、`libsharpyuv-*.dll`、`libopus-*.dll`：
    BSD-3-Clause；
  - `libvpl-*.dll`：MIT；`zlib1-*.dll`：zlib；`libwinpthread-*.dll`：MIT AND BSD-3-Clause。
- PyAV 的二进制构建来自 <https://github.com/PyAV-Org/pyav-ffmpeg>；对应 release 的构建脚本和
  FFmpeg 源码应随发行附件提供。

### CTranslate2 4.8.3

- 主体 MIT 许可，见 `ctranslate2-LICENSE.txt`。
- `libiomp5md.dll` 为未修改的 Intel OpenMP Runtime 2025.3.0.640，按 Intel Simplified Software
  License (Version October 2022) 分发；同时附上 Intel 包中的 `third-party-programs.txt`。
- `ctranslate2.dll` 中可见 Intel oneMKL 相关字符串，wheel 未附带独立的 `mkl_*.dll`；若该
  DLL 以静态方式包含 oneMKL 代码，Intel Simplified Software License 也适用于该 Intel 库部分。
- 本 CPU 便携包已排除 NVIDIA `cudnn64_9.dll`（`ctranslate2.dll` 与 `_ext*.pyd` 的 PE 导入表
  不引用它，CPU 推理不依赖它）；因此本包不分发 NVIDIA cuDNN 二进制。

### ONNX Runtime 1.31.0

- MIT 许可；包内 `runtime/python/Lib/site-packages/onnxruntime/LICENSE` 与
  `runtime/python/Lib/site-packages/onnxruntime/ThirdPartyNotices.txt` 必须保留。
  `ThirdPartyNotices.txt` 已包含 Intel MKL 等第三方许可。

### 其他 Python 包

各包的版本、dist-info 许可元数据和随包保留的许可文件见仓库的
`packaging/windows-cpu/第三方组件说明.md` 与 `requirements.lock`。本目录额外补齐了
`flatbuffers`、`tokenizers`、`ctranslate2` 在 wheel 中没有携带的许可全文。

## 对应源代码与书面要约

Classnote 源代码以 MIT 许可发布；Windows CPU 便携包二进制因整合上述 GPL 组件，按 GPL 义务分发。
发布便携包时，应同时提供与所分发二进制对应的源代码：

- **FFmpeg 9.0.2**：<https://github.com/FFmpeg/FFmpeg/commit/946fcce07b>，以及
  <https://www.gyan.dev/ffmpeg/builds/> 对应构建的配置/脚本；构建启用的其它 GPL 兼容库
  （如 `libxvid`、`libvidstab` 等）也需按适用许可纳入。
- **PyAV 19.0.2 / pyav-ffmpeg**：<https://github.com/PyAV-Org/PyAV> 与
  <https://github.com/PyAV-Org/pyav-ffmpeg>（对应 FFmpeg 9.0.2 release 的源码与构建脚本，
  含其 FFmpeg 构建配置）。
- **x264 / x265**：<https://code.videolan.org/videolan/x264>、
  <https://github.com/videolan/x265>。
- 发布者可随 Release 附件提供 `<Release 配套源码归档>`，包含上述源码、构建脚本和适用配置；
  若不随二进制分发对应源码，则应提供符合 GPL 要求的书面要约（有效期至少三年）。
