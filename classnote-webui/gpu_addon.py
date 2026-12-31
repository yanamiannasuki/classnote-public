# -*- coding: utf-8 -*-
"""GPU 运行包（G2 Addon）：本机探测、一键联网下载、安全解压与卸载。

产物安装位置固定为便携目录下的 ``runtime/cuda-lib/``，与 CPU 主包、用户数据
(``userdata/``) 完全隔离；安装/卸载都不会改写 ``courses.yaml``，默认设备仍
保持 ``cpu``，由用户在界面上手动切换。

安全约束（与 server.py 的“本地信任边界”同一套思路）：
* 下载前先查本机是否已有可用的 cuBLAS 12 / cuDNN 9（复用 ``jobs`` 的探测），
  已有则不再下载；
* 压缩包必须通过 SHA256 校验（期望值来自环境变量、调用方参数或同目录
  ``<url>.sha256`` 校验文件），不匹配直接删除临时文件；
* 解压逐条校验条目路径：拒绝绝对路径、盘符、``..``、符号链接/目录联接，
  并限制解压总大小；
* 卸载只删除 ``runtime/cuda-lib/`` 自身，且目录内出现任何链接/联接时拒绝删除。
"""
import hashlib
import json
import os
import shutil
import stat
import threading
import time
import uuid
import urllib.error
import urllib.request
import zipfile

ADDON_VERSION = "0.1.0"
ADDON_REQUIRED_DLLS = ("cublas64_12.dll", "cudnn64_9.dll")
RELEASE_DOWNLOAD_BASE = "https://github.com/yanamiannasuki/classnote-public/releases/download"
ADDON_ZIP_NAME = "Classnote-GPU-v%s.zip" % ADDON_VERSION
DEFAULT_DOWNLOAD_URL = "%s/v%s/%s" % (RELEASE_DOWNLOAD_BASE, ADDON_VERSION, ADDON_ZIP_NAME)
MAX_EXTRACT_BYTES = 4 * 1024 ** 3
CHUNK_SIZE = 1024 * 1024
MIN_REQUIRED_FREE_BYTES = 200 * 1024 ** 2

_lock = threading.RLock()
_tasks = {}            # addon_dir -> task dict
_env_applied = {}      # env key -> 原值（None 表示原先不存在）


class _Cancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# 路径与链路判断
# ---------------------------------------------------------------------------

def _is_reparse(path):
    """符号链接 / 目录联接 / 其它重解析点都算链接。"""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & 0x400) or bool(
        getattr(info, "st_reparse_tag", 0))


def _has_reparse(root, target):
    """root 之下到 target（含 target）任意一层是链接，或 target 不在 root 下。"""
    root_abs = os.path.abspath(str(root))
    target_abs = os.path.abspath(str(target))
    try:
        rel = os.path.relpath(target_abs, root_abs)
    except ValueError:
        return True
    if rel == ".." or rel.startswith(".." + os.sep):
        return True
    current = root_abs
    for part in rel.split(os.sep):
        if part in ("", "."):
            continue
        current = os.path.join(current, part)
        if os.path.lexists(current) and _is_reparse(current):
            return True
    return False


def portable_root(root):
    """便携目录根：CLASSNOTE_CODE_ROOT=<portable>/app/classnote 时上溯两级。"""
    code = os.environ.get("CLASSNOTE_CODE_ROOT")
    if code:
        return os.path.abspath(os.path.join(code, "..", ".."))
    data = os.environ.get("CLASSNOTE_DATA_ROOT")
    if data:
        return os.path.abspath(os.path.join(data, ".."))
    return os.path.abspath(str(root))


def addon_dir(root):
    return os.path.join(portable_root(root), "runtime", "cuda-lib")


def _runtime_dir(root):
    return os.path.join(portable_root(root), "runtime")


def _manifest_path(directory):
    return os.path.join(directory, "addon-manifest.json")


def _addon_installed(directory):
    try:
        if not os.path.isdir(directory) or _is_reparse(directory):
            return False
        if not all(os.path.isfile(os.path.join(directory, dll))
                   for dll in ADDON_REQUIRED_DLLS):
            return False
        # 任一必需 DLL 本身是链接也不认
        return not any(_is_reparse(os.path.join(directory, dll))
                       for dll in ADDON_REQUIRED_DLLS)
    except OSError:
        return False


def _read_manifest(directory):
    try:
        with open(_manifest_path(directory), "r", encoding="utf-8") as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _dir_size(directory):
    total = 0
    for base, _dirs, files in os.walk(directory, followlinks=False):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def _disk_free(path):
    return shutil.disk_usage(path).free


# ---------------------------------------------------------------------------
# 环境变量：让 jobs/_has_cuda_runtime 与 dll_paths 看见 Addon 目录
# ---------------------------------------------------------------------------

def activate(root):
    """Addon 已安装时把运行库目录与端口变体告诉进程内其它模块。

    只做“补位”：外部已经显式设置的 CLASSNOTE_CUDA_LIB_DIR /
    CLASSNOTE_PORTABLE_VARIANT 不被覆盖。
    """
    directory = addon_dir(root)
    if not _addon_installed(directory):
        return False
    target = os.path.abspath(directory)
    for key, value in (("CLASSNOTE_CUDA_LIB_DIR", target),
                       ("CLASSNOTE_PORTABLE_VARIANT", "gpu")):
        current = os.environ.get(key)
        if key in _env_applied:
            os.environ[key] = value
            continue
        if current and current != value:
            continue          # 用户显式指定了别的来源，尊重它
        _env_applied[key] = current
        os.environ[key] = value
    return True


def deactivate():
    """撤销 activate() 写入的环境变量，恢复原值。"""
    for key, old in list(_env_applied.items()):
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old
    _env_applied.clear()


def _sync_env(root):
    if _addon_installed(addon_dir(root)):
        activate(root)
    elif _env_applied:
        deactivate()


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------

def _download_url():
    return (os.environ.get("CLASSNOTE_GPU_ADDON_URL") or "").strip() or DEFAULT_DOWNLOAD_URL


def _expected_sha256(explicit=None):
    value = (explicit or os.environ.get("CLASSNOTE_GPU_ADDON_SHA256") or "").strip().lower()
    if value and (len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value)):
        raise ValueError("GPU 运行包 SHA256 配置格式不正确")
    return value


def probe(root):
    """汇总本机显卡/运行库探测结果、Addon 状态与下载任务进度。"""
    import jobs

    _sync_env(root)
    directory = addon_dir(root)
    gpu = jobs._gpu_info()
    gpu_available = bool(gpu.get("available"))
    addon_installed = _addon_installed(directory)
    manifest = _read_manifest(directory) if addon_installed else None
    runtime_available = bool(jobs._has_cuda_runtime())
    if addon_installed:
        source = "addon"
    elif runtime_available:
        source = "system"
    else:
        source = ""

    if not gpu_available:
        reason = "未检测到 NVIDIA 显卡，无需下载 GPU 运行包"
    elif addon_installed:
        reason = ""
    elif runtime_available:
        reason = "已在本机检测到 CUDA/cuDNN 运行库，可直接使用 GPU"
    else:
        reason = ("检测到 NVIDIA 显卡 %s，但缺少 CUDA 运行库（%s / %s），可下载 GPU 运行包"
                  % (gpu.get("name") or "", ADDON_REQUIRED_DLLS[0], ADDON_REQUIRED_DLLS[1]))

    with _lock:
        task = _public_task(_tasks.get(directory))
    return {
        "version": ADDON_VERSION,
        "assetName": ADDON_ZIP_NAME,
        "downloadUrl": _download_url(),
        "gpuAvailable": gpu_available,
        "gpuName": gpu.get("name") or "",
        "gpuMemoryFreeBytes": gpu.get("memoryFreeBytes"),
        "cudaRuntimeAvailable": runtime_available,
        "addonInstalled": addon_installed,
        "addonSource": source,
        "addonVersion": (manifest or {}).get("version", "") if addon_installed else "",
        "addonPath": os.path.relpath(directory, portable_root(root)),
        "addonBytes": _dir_size(directory) if addon_installed else 0,
        "installedAt": (manifest or {}).get("installedAt", "") if addon_installed else "",
        "canDownload": gpu_available and not addon_installed and not runtime_available,
        "reason": reason,
        "task": task,
    }


def status(root):
    return probe(root)


def is_downloading(root):
    directory = addon_dir(root)
    with _lock:
        task = _tasks.get(directory)
        return bool(task and _is_active(task))


# ---------------------------------------------------------------------------
# 下载任务
# ---------------------------------------------------------------------------

def _is_active(task):
    return bool(task and task.get("state") in ("downloading", "verifying", "extracting"))


def _public_task(task):
    if not task:
        return None
    return {k: v for k, v in task.items() if not k.startswith("_")}


def _set_state(task, state, message, error=""):
    task["state"] = state
    task["message"] = message
    task["error"] = error
    task["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class _Download:
    """urllib 的最小包装，测试里可通过 monkeypatch 替换为假流。"""

    def __init__(self, stream):
        self._stream = stream
        self.headers = getattr(stream, "headers", {}) or {}

    def read(self, size):
        return self._stream.read(size)

    def close(self):
        close = getattr(self._stream, "close", None)
        if close:
            close()


def _open_url(url, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": "Classnote-GPU-Addon"})
    return _Download(urllib.request.urlopen(request, timeout=timeout))


def _read_remote_text(url, limit=8192):
    response = _open_url(url)
    try:
        return response.read(limit).decode("utf-8", "replace")
    finally:
        response.close()


def _fetch_expected_sha256(url):
    text = _read_remote_text(url + ".sha256").strip()
    token = text.split()[0].lower() if text else ""
    if len(token) != 64 or any(ch not in "0123456789abcdef" for ch in token):
        raise ValueError("下载地址缺少有效的 %s 校验文件，已取消安装" % (url + ".sha256"))
    return token


def _content_length(response):
    try:
        value = int(response.headers.get("Content-Length") or 0)
        return value if value > 0 else 0
    except (TypeError, ValueError):
        return 0


def _chunks(stream, size=CHUNK_SIZE):
    while True:
        block = stream.read(size)
        if not block:
            break
        yield block


def _safe_extract(archive_path, staging, task=None):
    """把 zip 安全解压到 staging；任何可疑条目直接抛 ValueError。"""
    staging_abs = os.path.abspath(staging)
    total = 0
    try:
        with zipfile.ZipFile(archive_path) as archive:
            for info in archive.infolist():
                name = info.filename.replace("\\", "/")
                parts = [part for part in name.split("/") if part not in ("", ".")]
                if (not parts or name.startswith("/") or ".." in parts
                        or (parts and ":" in parts[0])):
                    raise ValueError("GPU 运行包包含非法路径：%s" % info.filename)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise ValueError("GPU 运行包包含符号链接：%s" % info.filename)
                target = os.path.join(staging_abs, *parts)
                if not os.path.realpath(target).startswith(
                        os.path.realpath(staging_abs) + os.sep):
                    raise ValueError("GPU 运行包条目越出目标目录：%s" % info.filename)
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                total += max(0, info.file_size)
                if total > MAX_EXTRACT_BYTES:
                    raise ValueError("GPU 运行包解压后体积超出上限")
                if _has_reparse(staging_abs, target):
                    raise ValueError("解压目标路径包含链接：%s" % info.filename)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with archive.open(info) as source, open(target, "xb") as output:
                    while True:
                        block = source.read(CHUNK_SIZE)
                        if not block:
                            break
                        output.write(block)
                        if task is not None:
                            task["extractedBytes"] = task.get("extractedBytes", 0) + len(block)
    except zipfile.BadZipFile as exc:
        raise ValueError("GPU 运行包文件已损坏：%s" % exc)


def _verify_staging(staging):
    """核对 manifest 与必需 DLL；返回 manifest。"""
    manifest = _read_manifest(staging)
    if manifest is None:
        raise ValueError("GPU 运行包缺少 addon-manifest.json")
    required = manifest.get("requiredDlls") or list(ADDON_REQUIRED_DLLS)
    for dll in required:
        if not os.path.isfile(os.path.join(staging, dll)):
            raise ValueError("GPU 运行包缺少运行库：%s" % dll)
    files = manifest.get("files") or []
    if not files:
        raise ValueError("addon-manifest.json 未列出任何文件")
    for entry in files:
        rel = str(entry.get("path") or "").replace("\\", "/")
        if not rel or ".." in rel.split("/") or rel.startswith("/"):
            raise ValueError("addon-manifest.json 包含非法路径")
        target = os.path.join(staging, *rel.split("/"))
        if not os.path.isfile(target):
            raise ValueError("GPU 运行包缺少文件：%s" % rel)
        expected = str(entry.get("sha256") or "").lower()
        if expected:
            with open(target, "rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != expected:
                raise ValueError("GPU 运行包文件校验失败：%s" % rel)
    return manifest


def _extract_and_install(archive_path, root, task, url, digest):
    directory = addon_dir(root)
    runtime = _runtime_dir(root)
    os.makedirs(runtime, exist_ok=True)
    if _has_reparse(runtime, directory) and os.path.lexists(directory):
        raise ValueError("GPU 运行包目录包含链接或目录联接")
    staging = os.path.join(runtime, ".gpu-addon-stage-" + uuid.uuid4().hex)
    backup = os.path.join(runtime, ".gpu-addon-old-" + uuid.uuid4().hex)
    try:
        os.makedirs(staging)
        _safe_extract(archive_path, staging, task)
        manifest = _verify_staging(staging)
        manifest["installedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        manifest["sourceUrl"] = url
        manifest["archiveSha256"] = digest
        with open(_manifest_path(staging), "w", encoding="utf-8") as stream:
            json.dump(manifest, stream, ensure_ascii=False, indent=2)
        moved_old = False
        try:
            if os.path.lexists(directory):
                os.rename(directory, backup)
                moved_old = True
            os.rename(staging, directory)
        except OSError:
            if moved_old and not os.path.lexists(directory):
                try:
                    os.rename(backup, directory)
                except OSError:
                    pass
            raise
        if moved_old:
            shutil.rmtree(backup, ignore_errors=True)
    finally:
        if os.path.isdir(staging):
            shutil.rmtree(staging, ignore_errors=True)


def _run_download(root, directory, task, url, sha256, timeout):
    runtime = _runtime_dir(root)
    part = os.path.join(runtime, ".gpu-addon-%s.part" % uuid.uuid4().hex)
    try:
        os.makedirs(runtime, exist_ok=True)
        if _has_reparse(runtime, part):
            raise ValueError("下载目录包含链接或目录联接")
        expected = _expected_sha256(sha256)
        if not expected:
            _set_state(task, "verifying", "正在读取官方 SHA256 校验值…")
            expected = _fetch_expected_sha256(url)
        if task["_cancel"].is_set():
            raise _Cancelled()
        _set_state(task, "downloading", "正在下载 GPU 运行包…")
        response = _open_url(url, timeout=timeout)
        try:
            total = _content_length(response)
            task["totalBytes"] = total
            required = max(total, MIN_REQUIRED_FREE_BYTES) * 2
            free = _disk_free(runtime)
            if free < required:
                raise ValueError(
                    "磁盘空间不足：安装 GPU 运行包约需 %s，当前可用 %s" % (
                        _human_bytes(required), _human_bytes(free)))
            digest = hashlib.sha256()
            with open(part, "xb") as output:
                for block in _chunks(response):
                    if task["_cancel"].is_set():
                        raise _Cancelled()
                    output.write(block)
                    digest.update(block)
                    task["bytes"] = task.get("bytes", 0) + len(block)
                    task["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        finally:
            response.close()
        if task["_cancel"].is_set():
            raise _Cancelled()
        actual = digest.hexdigest()
        if actual != expected:
            raise ValueError("GPU 运行包 SHA256 校验失败，已删除下载文件")
        _set_state(task, "extracting", "正在校验并解压 GPU 运行包…")
        _extract_and_install(part, root, task, url, actual)
        activate(root)
        task["totalBytes"] = task["bytes"]
        _set_state(task, "done",
                   "GPU 运行包已就绪，默认仍为 CPU，可在下方手动切换为 GPU")
    except _Cancelled:
        _set_state(task, "cancelled", "已取消下载，可重试")
    except ValueError as exc:
        _set_state(task, "failed", "GPU 运行包安装失败：%s" % exc, str(exc))
    except urllib.error.URLError as exc:
        _set_state(task, "failed", "GPU 运行包下载失败：网络不可用（%s）" % exc.reason, str(exc))
    except OSError as exc:
        _set_state(task, "failed", "GPU 运行包下载失败：%s" % exc, str(exc))
    except Exception as exc:                              # noqa: BLE001
        _set_state(task, "failed", "GPU 运行包安装失败：%s" % exc, str(exc))
    finally:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass


def _human_bytes(value):
    value = float(value or 0)
    if value >= 1024 ** 3:
        return "%.1f GB" % (value / 1024 ** 3)
    return "%.0f MB" % (value / 1024 ** 2)


def start(root, url=None, sha256=None, timeout=30):
    """开始下载并安装 GPU 运行包；立即返回当前任务快照。"""
    import jobs

    directory = addon_dir(root)
    with _lock:
        _sync_env(root)
        existing = _tasks.get(directory)
        if _is_active(existing):
            raise ValueError("GPU 运行包正在下载，请等待完成或先取消")
        if _addon_installed(directory):
            raise ValueError("GPU 运行包已经安装，无需重复下载")
        if not jobs._gpu_info().get("available"):
            raise ValueError("未检测到 NVIDIA 显卡，无需下载 GPU 运行包")
        if jobs._has_cuda_runtime():
            raise ValueError("本机已检测到 CUDA/cuDNN 运行库，无需下载 GPU 运行包")
        resolved_url = (url or "").strip() or _download_url()
        if not resolved_url.lower().startswith(("https://", "http://")):
            raise ValueError("GPU 运行包下载地址无效")
        runtime = _runtime_dir(root)
        if os.path.lexists(runtime) and _has_reparse(portable_root(root), runtime):
            raise ValueError("运行库目录包含链接或目录联接")
        task = {
            "state": "downloading",
            "message": "准备下载 GPU 运行包…",
            "error": "",
            "bytes": 0,
            "totalBytes": 0,
            "version": ADDON_VERSION,
            "assetName": ADDON_ZIP_NAME,
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "_cancel": threading.Event(),
        }
        worker = threading.Thread(target=_run_download,
                                  args=(root, directory, task, resolved_url,
                                        _expected_sha256(sha256), timeout),
                                  daemon=True)
        task["_thread"] = worker
        _tasks[directory] = task
        worker.start()
        return _public_task(task)


def cancel(root):
    """取消正在进行的下载；返回取消后的任务快照。"""
    directory = addon_dir(root)
    with _lock:
        task = _tasks.get(directory)
        if not _is_active(task):
            raise ValueError("当前没有正在进行的 GPU 运行包下载")
        task["_cancel"].set()
        worker = task.get("_thread")
        if task["state"] == "downloading":
            task["message"] = "正在取消…"
    if worker is not None and worker is not threading.current_thread():
        worker.join(10)
    with _lock:
        return _public_task(_tasks.get(directory))


def remove(root):
    """一键卸载：只删除 <portable>/runtime/cuda-lib/，不碰主包与 userdata/。"""
    directory = addon_dir(root)
    runtime = _runtime_dir(root)
    with _lock:
        task = _tasks.get(directory)
        if _is_active(task):
            raise ValueError("GPU 运行包正在下载，请先取消下载")
        if not os.path.lexists(directory):
            raise ValueError("GPU 运行包尚未安装")
        portable = os.path.abspath(portable_root(root))
        runtime_abs = os.path.abspath(runtime)
        directory_abs = os.path.abspath(directory)
        if os.path.commonpath([runtime_abs, directory_abs]) != runtime_abs:
            raise ValueError("GPU 运行包目录位置异常，已拒绝删除")
        if _has_reparse(portable, directory):
            raise ValueError("GPU 运行包目录包含链接或目录联接，已拒绝删除")
        if not os.path.isdir(directory_abs):
            raise ValueError("GPU 运行包目录不存在")
        for base, dirs, files in os.walk(directory_abs, followlinks=False):
            for name in dirs + files:
                if _is_reparse(os.path.join(base, name)):
                    raise ValueError("GPU 运行包目录内含链接，已拒绝删除")
        shutil.rmtree(directory_abs)
        _tasks.pop(directory, None)
        if _env_applied:
            deactivate()
        return {"removed": True, "addonInstalled": False,
                "message": "已移除 GPU 运行包，CPU 主包与用户数据未受影响"}
