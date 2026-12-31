# -*- coding: utf-8 -*-
"""GPU 运行包（G2 Addon）回归测试（全部 mock，不实际联网下载大包）。

覆盖：
* 本机已探测到 CUDA 运行库时跳过下载；
* 下载文件 SHA256 不匹配时拒绝安装并清理临时文件；
* 压缩包路径穿越 / 符号链接条目 / 重解析点目录被拒绝；
* 下载取消后重试成功；
* 安装后不改写 courses.yaml 默认设备（保持 cpu）；
* 卸载只删除 <portable>/runtime/cuda-lib/，不碰 userdata/；
* server.py 的 GET/POST 接口鉴权与错误映射；
* build_addon.py 与 gpu_addon.py 的产物/安装契约；
* index.html 的 GPU 运行包面板静态检查。
"""
import hashlib
import importlib.util
import io
import json
import os
import stat
import threading
import zipfile
from pathlib import Path

import pytest

import gpu_addon

from http_helpers import json_body, json_post_headers, raw_request

WEBUI = Path(__file__).resolve().parent.parent
PKG_GPU = WEBUI.parent / "packaging" / "windows-gpu"
HTML = (WEBUI / "index.html").read_text(encoding="utf-8")
ADDON_URL = "https://example.test/Classnote-GPU-v0.1.0.zip"


def sha(data):
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 夹具与替身
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def clean_state():
    gpu_addon._tasks.clear()
    gpu_addon._env_applied.clear()
    yield
    gpu_addon.deactivate()
    gpu_addon._tasks.clear()


@pytest.fixture
def portable(tmp_path, monkeypatch):
    """模拟便携包目录：<root>/app/classnote 为代码根，userdata 为用户数据。"""
    import jobs

    root = tmp_path / "portable"
    (root / "app" / "classnote").mkdir(parents=True)
    (root / "userdata").mkdir()
    monkeypatch.setenv("CLASSNOTE_CODE_ROOT", str(root / "app" / "classnote"))
    monkeypatch.delenv("CLASSNOTE_CUDA_LIB_DIR", raising=False)
    monkeypatch.delenv("CLASSNOTE_PORTABLE_VARIANT", raising=False)
    monkeypatch.delenv("CLASSNOTE_GPU_ADDON_URL", raising=False)
    monkeypatch.delenv("CLASSNOTE_GPU_ADDON_SHA256", raising=False)
    monkeypatch.setattr(jobs, "_gpu_info",
                        lambda: {"available": True, "name": "NVIDIA RTX Test"})
    monkeypatch.setattr(jobs, "_cuda_dll_candidates",
                        lambda: [p for p in [os.environ.get("CLASSNOTE_CUDA_LIB_DIR")] if p])
    monkeypatch.setattr(gpu_addon, "_disk_free", lambda path: 50 * 1024 ** 3)
    gpu_addon.deactivate()
    yield root
    gpu_addon.deactivate()
    gpu_addon._tasks.clear()


class FakeResponse:
    def __init__(self, data, chunk=None):
        self.data = data
        self.pos = 0
        self.headers = {"Content-Length": str(len(data))}
        self.chunk = chunk

    def read(self, size):
        size = min(size, self.chunk) if self.chunk else size
        block = self.data[self.pos:self.pos + size]
        self.pos += len(block)
        return block

    def close(self):
        pass


def make_opener(zip_bytes, sha_hex=None):
    def _open(url, timeout=30):
        if url.endswith(".sha256"):
            text = "%s  Classnote-GPU-v0.1.0.zip\n" % (sha_hex or sha(zip_bytes))
            return FakeResponse(text.encode("utf-8"))
        return FakeResponse(zip_bytes)
    return _open


def make_manifest(files, version="0.1.0"):
    entries = [{"path": name, "sha256": sha(data), "bytes": len(data)}
               for name, data in sorted(files.items())]
    return {"name": "Classnote GPU Addon", "version": version,
            "requiredDlls": ["cublas64_12.dll", "cudnn64_9.dll"], "files": entries}


DEFAULT_FILES = {"cublas64_12.dll": b"cublas-dll", "cudnn64_9.dll": b"cudnn-dll"}


def addon_zip_bytes(files=None, extra=(), manifest=True, version="0.1.0"):
    files = dict(files or DEFAULT_FILES)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        if manifest:
            archive.writestr("addon-manifest.json",
                             json.dumps(make_manifest(files, version)))
        for entry, data in extra:
            archive.writestr(entry, data)
    return buffer.getvalue()


def wait_task(root, timeout=10):
    task = gpu_addon._tasks.get(gpu_addon.addon_dir(root))
    thread = task.get("_thread") if task else None
    if thread is not None:
        thread.join(timeout)
        assert not thread.is_alive(), "GPU 运行包下载线程未在超时内结束"
    return gpu_addon.status(root)


def install_fake(root, monkeypatch, zip_bytes, sha_value=None):
    monkeypatch.setattr(gpu_addon, "_open_url", make_opener(zip_bytes))
    gpu_addon.start(root, url=ADDON_URL, sha256=sha_value or sha(zip_bytes))
    return wait_task(root)


# ---------------------------------------------------------------------------
# 探测与跳过下载
# ---------------------------------------------------------------------------

def test_probe_reports_gpu_and_missing_runtime(portable):
    status = gpu_addon.status(portable)
    assert status["gpuAvailable"] is True
    assert status["gpuName"] == "NVIDIA RTX Test"
    assert status["addonInstalled"] is False
    assert status["cudaRuntimeAvailable"] is False
    assert status["canDownload"] is True
    assert "缺少 CUDA 运行库" in status["reason"]
    assert status["addonPath"] == os.path.join("runtime", "cuda-lib")


def test_existing_local_runtime_skips_download(portable, monkeypatch):
    import jobs

    monkeypatch.setattr(jobs, "_has_cuda_runtime", lambda: True)
    status = gpu_addon.status(portable)
    assert status["cudaRuntimeAvailable"] is True
    assert status["canDownload"] is False
    assert status["reason"] == "已在本机检测到 CUDA/cuDNN 运行库，可直接使用 GPU"
    with pytest.raises(ValueError, match="无需下载"):
        gpu_addon.start(portable, url=ADDON_URL)


def test_no_nvidia_gpu_skips_download(portable, monkeypatch):
    import jobs

    monkeypatch.setattr(jobs, "_gpu_info", lambda: {"available": False})
    status = gpu_addon.status(portable)
    assert status["canDownload"] is False
    assert "未检测到 NVIDIA 显卡" in status["reason"]
    with pytest.raises(ValueError, match="无需下载"):
        gpu_addon.start(portable, url=ADDON_URL)


# ---------------------------------------------------------------------------
# 下载校验与安全解压
# ---------------------------------------------------------------------------

def test_sha256_mismatch_is_rejected(portable, monkeypatch):
    payload = addon_zip_bytes()
    status = install_fake(portable, monkeypatch, payload, sha_value="0" * 64)
    task = status["task"]
    assert task["state"] == "failed"
    assert "SHA256 校验失败" in task["message"]
    assert status["addonInstalled"] is False
    assert not any(p.name.startswith(".gpu-addon-")
                   for p in (portable / "runtime").iterdir())


def test_sidecar_sha256_is_used_when_not_given(portable, monkeypatch):
    payload = addon_zip_bytes()
    monkeypatch.setattr(gpu_addon, "_open_url", make_opener(payload))
    gpu_addon.start(portable, url=ADDON_URL)          # 不传 sha256，走 .sha256 校验文件
    status = wait_task(portable)
    assert status["task"]["state"] == "done"
    assert status["addonInstalled"] is True


def test_zip_slip_entry_is_rejected(portable, monkeypatch):
    payload = addon_zip_bytes(extra=[("../evil.dll", b"evil")])
    status = install_fake(portable, monkeypatch, payload)
    assert status["task"]["state"] == "failed"
    assert "非法路径" in status["task"]["message"]
    assert status["addonInstalled"] is False
    assert not (portable / "runtime" / "evil.dll").exists()
    assert not (portable / "evil.dll").exists()


def test_symlink_entry_is_rejected(portable, monkeypatch):
    link = zipfile.ZipInfo("link.dll")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    payload = addon_zip_bytes(extra=[(link, b"cublas-dll")])
    status = install_fake(portable, monkeypatch, payload)
    assert status["task"]["state"] == "failed"
    assert "符号链接" in status["task"]["message"]
    assert status["addonInstalled"] is False


def test_reparse_runtime_dir_is_rejected(portable, monkeypatch):
    runtime = portable / "runtime"
    runtime.mkdir()
    target = os.path.abspath(str(runtime))
    monkeypatch.setattr(gpu_addon, "_is_reparse",
                        lambda path: os.path.abspath(str(path)) == target)
    with pytest.raises(ValueError, match="链接或目录联接"):
        gpu_addon.start(portable, url=ADDON_URL, sha256="0" * 64)


def test_manifest_hash_mismatch_is_rejected(portable, monkeypatch):
    files = dict(DEFAULT_FILES)
    manifest = make_manifest(files)
    manifest["files"][0]["sha256"] = "f" * 64
    payload = addon_zip_bytes(files=files, manifest=False,
                              extra=[("addon-manifest.json", json.dumps(manifest))])
    status = install_fake(portable, monkeypatch, payload)
    assert status["task"]["state"] == "failed"
    assert "文件校验失败" in status["task"]["message"]
    assert status["addonInstalled"] is False


# ---------------------------------------------------------------------------
# 取消与重试
# ---------------------------------------------------------------------------

def test_cancel_then_retry(portable, monkeypatch):
    payload = addon_zip_bytes()
    gate = threading.Event()
    started = threading.Event()

    class GatedResponse(FakeResponse):
        def __init__(self, data):
            super().__init__(data)
            self.first = True

        def read(self, size):
            if self.first:
                self.first = False
                started.set()
                block = self.data[:8]
                self.pos = 8
                return block
            gate.wait(5)
            return super().read(size)

    monkeypatch.setattr(gpu_addon, "_open_url",
                        lambda url, timeout=30: GatedResponse(payload))
    gpu_addon.start(portable, url=ADDON_URL, sha256=sha(payload))
    assert started.wait(5)
    threading.Timer(0.2, gate.set).start()
    snap = gpu_addon.cancel(portable)
    assert snap["state"] == "cancelled"
    assert "可重试" in snap["message"]
    assert not gpu_addon.probe(portable)["addonInstalled"]
    with pytest.raises(ValueError):
        gpu_addon.cancel(portable)

    # 重试：同一入口重新下载并安装成功
    monkeypatch.setattr(gpu_addon, "_open_url", make_opener(payload))
    gpu_addon.start(portable, url=ADDON_URL, sha256=sha(payload))
    status = wait_task(portable)
    assert status["task"]["state"] == "done"
    assert status["addonInstalled"] is True


# ---------------------------------------------------------------------------
# 安装效果：不改 courses.yaml；卸载只删 Addon 目录
# ---------------------------------------------------------------------------

def test_install_keeps_default_cpu_device_and_does_not_touch_yaml(portable, monkeypatch):
    userdata = portable / "userdata"
    config = userdata / "courses.yaml"
    original = "defaults:\n  whisper_model: small\n  compute_type: int8\n  device: cpu\ncourses:\n"
    config.write_text(original, encoding="utf-8")

    status = install_fake(portable, monkeypatch, addon_zip_bytes())
    assert status["task"]["state"] == "done"
    assert "默认仍为 CPU" in status["task"]["message"]
    assert status["addonInstalled"] is True
    assert status["addonSource"] == "addon"
    assert status["cudaRuntimeAvailable"] is True
    assert status["canDownload"] is False
    assert config.read_text(encoding="utf-8") == original

    manifest = json.loads((Path(status_path(portable)) / "addon-manifest.json")
                          .read_text(encoding="utf-8"))
    assert manifest["version"] == "0.1.0"
    assert manifest["installedAt"]
    assert manifest["archiveSha256"]
    assert os.environ["CLASSNOTE_CUDA_LIB_DIR"] == os.path.abspath(status_path(portable))
    assert os.environ["CLASSNOTE_PORTABLE_VARIANT"] == "gpu"


def status_path(portable):
    return gpu_addon.addon_dir(str(portable))


def test_remove_only_deletes_addon_and_keeps_userdata(portable, monkeypatch):
    userdata = portable / "userdata"
    (userdata / "courses.yaml").write_text("defaults:\n  device: cpu\n", encoding="utf-8")
    (userdata / "data").mkdir()
    (userdata / "data" / "笔记.md").write_text("keep me", encoding="utf-8")
    install_fake(portable, monkeypatch, addon_zip_bytes())
    assert gpu_addon.status(portable)["addonInstalled"] is True

    result = gpu_addon.remove(str(portable))
    assert result["removed"] is True
    assert not os.path.exists(gpu_addon.addon_dir(str(portable)))
    assert (userdata / "courses.yaml").read_text(encoding="utf-8") == "defaults:\n  device: cpu\n"
    assert (userdata / "data" / "笔记.md").read_text(encoding="utf-8") == "keep me"
    assert "CLASSNOTE_CUDA_LIB_DIR" not in os.environ
    assert "CLASSNOTE_PORTABLE_VARIANT" not in os.environ
    status = gpu_addon.status(portable)
    assert status["addonInstalled"] is False
    assert status["cudaRuntimeAvailable"] is False
    assert status["canDownload"] is True
    with pytest.raises(ValueError, match="尚未安装"):
        gpu_addon.remove(str(portable))


def test_remove_refuses_when_links_inside(portable, monkeypatch):
    install_fake(portable, monkeypatch, addon_zip_bytes())
    directory = gpu_addon.addon_dir(str(portable))
    dll = os.path.join(directory, "cublas64_12.dll")
    monkeypatch.setattr(gpu_addon, "_is_reparse",
                        lambda path: os.path.abspath(str(path)) == os.path.abspath(dll))
    with pytest.raises(ValueError, match="已拒绝删除"):
        gpu_addon.remove(str(portable))
    assert os.path.isdir(directory)


def test_remove_requires_no_active_download(portable, monkeypatch):
    payload = addon_zip_bytes()
    gate = threading.Event()
    started = threading.Event()

    class GatedResponse(FakeResponse):
        def __init__(self, data):
            super().__init__(data)
            self.first = True

        def read(self, size):
            if self.first:
                self.first = False
                started.set()
                self.pos = 8
                return self.data[:8]
            gate.wait(5)
            return super().read(size)

    monkeypatch.setattr(gpu_addon, "_open_url",
                        lambda url, timeout=30: GatedResponse(payload))
    gpu_addon.start(portable, url=ADDON_URL, sha256=sha(payload))
    assert started.wait(5)
    with pytest.raises(ValueError, match="先取消下载"):
        gpu_addon.remove(str(portable))
    gate.set()
    wait_task(portable)


# ---------------------------------------------------------------------------
# server.py 接口
# ---------------------------------------------------------------------------

def test_server_gpu_addon_routes(live, monkeypatch):
    monkeypatch.setattr(gpu_addon, "status", lambda root: {
        "addonInstalled": False, "canDownload": True, "task": None,
        "reason": "检测到 NVIDIA 显卡，缺少 CUDA 运行库"})
    monkeypatch.setattr(gpu_addon, "start", lambda root: {
        "state": "downloading", "bytes": 0, "totalBytes": 100})
    monkeypatch.setattr(gpu_addon, "cancel", lambda root: {
        "state": "cancelled", "message": "已取消下载，可重试"})

    def _remove(root):
        raise ValueError("GPU 运行包尚未安装")
    monkeypatch.setattr(gpu_addon, "remove", _remove)

    port = live["port"]
    status, body = raw_request(port, "GET", "/api/gpu/addon",
                               json_post_headers(port, token=live["token"]))
    assert status == 200
    assert json.loads(body)["canDownload"] is True

    status, body = raw_request(port, "POST", "/api/gpu/addon/download",
                               json_post_headers(port, token=live["token"]),
                               json_body())
    assert status == 202
    assert json.loads(body)["state"] == "downloading"

    status, body = raw_request(port, "POST", "/api/gpu/addon/remove",
                               json_post_headers(port, token=live["token"]),
                               json_body())
    assert status == 400
    assert "尚未安装" in json.loads(body)["error"]

    # 写接口必须带本地 token
    status, _ = raw_request(port, "POST", "/api/gpu/addon/download",
                            json_post_headers(port), json_body())
    assert status == 403
    status, _ = raw_request(port, "POST", "/api/gpu/addon/cancel",
                            json_post_headers(port), json_body())
    assert status == 403


# ---------------------------------------------------------------------------
# build_addon.py 契约
# ---------------------------------------------------------------------------

def _load_build_module():
    spec = importlib.util.spec_from_file_location(
        "build_addon", PKG_GPU / "build_addon.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_fake_wheel(path, package, dlls):
    prefix = "nvidia/cublas/bin/" if "cublas" in package else "nvidia/cudnn/bin/"
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in dlls.items():
            archive.writestr(prefix + name, data)
        archive.writestr("%s-9.9.dist-info/licenses/LICENSE" % package.replace("-", "_"),
                         b"license text")
    return path


def test_lock_file_declares_only_nvidia_runtime():
    module = _load_build_module()
    entries = module.parse_lock(PKG_GPU / "requirements.gpu.lock")
    assert [e["name"] for e in entries] == ["nvidia-cublas-cu12", "nvidia-cudnn-cu12"]
    assert all(len(e["sha256"]) == 64 for e in entries)
    assert entries[0]["version"].startswith("12.")
    assert entries[1]["version"].startswith("9.")


def test_build_addon_produces_installable_zip(tmp_path, portable, monkeypatch):
    module = _load_build_module()
    cublas = _make_fake_wheel(tmp_path / "cublas.whl", "nvidia-cublas-cu12",
                              {"cublas64_12.dll": b"cublas-real", "cublasLt64_12.dll": b"lt"})
    cudnn = _make_fake_wheel(tmp_path / "cudnn.whl", "nvidia-cudnn-cu12",
                             {"cudnn64_9.dll": b"cudnn-real", "cudnn_ops64_9.dll": b"ops"})
    entries = [
        {"name": "nvidia-cublas-cu12", "version": "1.0", "sha256": sha(cublas.read_bytes())},
        {"name": "nvidia-cudnn-cu12", "version": "1.0", "sha256": sha(cudnn.read_bytes())},
    ]
    output = tmp_path / "out" / "Classnote-GPU-v0.1.0.zip"
    result = module.assemble(
        {"nvidia-cublas-cu12": cublas, "nvidia-cudnn-cu12": cudnn},
        "0.1.0", output, entries)
    assert output.is_file()
    assert result["sha256"] == sha(output.read_bytes())
    sidecar = Path(result["sidecar"])
    assert sidecar.read_text(encoding="utf-8").startswith(result["sha256"])
    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
    assert {"cublas64_12.dll", "cudnn64_9.dll", "addon-manifest.json"} <= names
    assert any(name.startswith("licenses/nvidia-cublas-cu12/") for name in names)
    manifest = json.loads(zipfile.ZipFile(output).read("addon-manifest.json").decode("utf-8"))
    assert manifest["requiredDlls"] == ["cublas64_12.dll", "cudnn64_9.dll"]
    assert {c["name"] for c in manifest["components"]} == {
        "nvidia-cublas-cu12", "nvidia-cudnn-cu12"}

    # 产物可直接被 gpu_addon 校验并安装
    status = install_fake(portable, monkeypatch, output.read_bytes(),
                          sha_value=result["sha256"])
    assert status["task"]["state"] == "done"
    assert status["addonInstalled"] is True
    installed = Path(gpu_addon.addon_dir(str(portable)))
    assert (installed / "cudnn_ops64_9.dll").read_bytes() == b"ops"
    assert (installed / "licenses" / "nvidia-cudnn-cu12" / "LICENSE").is_file()


def test_build_addon_rejects_missing_required_dll(tmp_path):
    module = _load_build_module()
    cublas = _make_fake_wheel(tmp_path / "cublas.whl", "nvidia-cublas-cu12",
                              {"cublas64_12.dll": b"x"})
    cudnn = _make_fake_wheel(tmp_path / "cudnn.whl", "nvidia-cudnn-cu12",
                             {"cudnn_ops64_9.dll": b"no main dll"})
    entries = [
        {"name": "nvidia-cublas-cu12", "version": "1.0", "sha256": sha(cublas.read_bytes())},
        {"name": "nvidia-cudnn-cu12", "version": "1.0", "sha256": sha(cudnn.read_bytes())},
    ]
    with pytest.raises(module.BuildError, match="cudnn64_9.dll"):
        module.assemble({"nvidia-cublas-cu12": cublas, "nvidia-cudnn-cu12": cudnn},
                        "0.1.0", tmp_path / "o.zip", entries)


# ---------------------------------------------------------------------------
# 前端静态检查
# ---------------------------------------------------------------------------

def test_index_html_gpu_addon_panel():
    for marker in ('id="gpuAddonBox"', 'id="gpuAddonProbe"',
                   'id="gpuAddonActions"', 'id="gpuAddonProgress"',
                   'id="gpuAddonMessage"', "function refreshGpuAddon()",
                   "function renderGpuAddon(d)", "function gpuAddonAction(action,button)",
                   "/api/gpu/addon/download", "/api/gpu/addon/cancel",
                   "/api/gpu/addon/remove", "refreshGpuAddon();"):
        assert marker in HTML, marker
    assert "下载 GPU 运行包" in HTML
    assert "移除 GPU 运行包" in HTML
