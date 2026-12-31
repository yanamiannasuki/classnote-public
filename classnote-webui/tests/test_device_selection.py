# -*- coding: utf-8 -*-
"""CPU/GPU 设备选择（阶段 1）回归测试。

覆盖：
* _has_cuda_runtime() 轻量 DLL 探测（有/无 CUDA DLL、不 import torch）；
* _device_unavailable_reason() / validate_device_choice() 在有/无 GPU、
  有/无 CUDA 运行库、CPU 便携包模式下的行为；
* /api/runtime 返回 cudaRuntimeAvailable / gpuUnavailableReason；
* /api/process 与 /api/standalone 的 device 校验、透传、400 拦截与暂存清理；
* CPU 模式下 CUDA 专用精度回退 int8；
* 前端 #courseDevice / #standaloneDevice 静态检查。
"""
import builtins
import json
import shutil
from pathlib import Path

import pytest

from http_helpers import json_body, json_post_headers, raw_request

WEBUI = Path(__file__).resolve().parent.parent
HTML = (WEBUI / "index.html").read_text(encoding="utf-8")

BASE_YAML = (
    "# 课程注册表\n"
    "defaults:\n"
    "  whisper_model: tiny  # keep model comment\n"
    "  compute_type: {compute}\n"
    "  device: {device}  # keep device comment\n"
    "  language: zh\n"
    "\n"
    "courses:\n"
    "  - id: demo\n"
    "    name: 演示课程\n"
    "    data_dir: 演示课程\n"
    "    language: zh\n"
)


def _write_project(root, device="cuda", compute="int8_float16"):
    root = Path(root)
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    summarize = WEBUI.parent / "classnote" / "src" / "summarize.py"
    if not (src / "summarize.py").exists():
        shutil.copy2(summarize, src / "summarize.py")
    (root / "courses.yaml").write_text(
        BASE_YAML.format(device=device, compute=compute), encoding="utf-8")


def _post(live, path, payload):
    return raw_request(
        live["port"], "POST", path,
        json_post_headers(live["port"], token=live["token"]),
        json_body(**payload))


def _get(live, path):
    return raw_request(
        live["port"], "GET", path,
        json_post_headers(live["port"], token=live["token"]))


def _stub_api_preflight(monkeypatch, jobs_mod, server):
    """隔离模型下载与付费 API，只考察设备参数链路。"""
    monkeypatch.setattr(jobs_mod, "_validate_task_model", lambda *a, **k: "tiny")
    monkeypatch.setattr(jobs_mod, "_recheck_model_available", lambda *a, **k: "tiny")
    monkeypatch.setattr(jobs_mod, "_check_disk_space", lambda *a, **k: None)
    monkeypatch.setattr(server, "_deepseek_preflight_error", lambda *a, **k: None)
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: ("sk-test", "测试"))


def test_has_cuda_runtime_requires_both_dlls_and_never_imports_torch(tmp_path, monkeypatch):
    """cuBLAS 12 + cuDNN 9 同时可见才算 CUDA 运行库就绪，且探测不 import torch。"""
    import jobs

    monkeypatch.setattr(jobs, "_cuda_dll_candidates", lambda: [str(tmp_path)])
    real_import = builtins.__import__

    def _blocked_import(name, *args, **kwargs):
        if name == "torch" or name.startswith("torch."):
            raise AssertionError("CUDA 探测不得 import torch")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    assert jobs._has_cuda_runtime() is False

    (tmp_path / "cublas64_12.dll").write_bytes(b"dll")
    assert jobs._has_cuda_runtime() is False

    (tmp_path / "cudnn64_9.dll").write_bytes(b"dll")
    assert jobs._has_cuda_runtime() is True


def test_cuda_dll_candidates_honor_env_dirs(tmp_path, monkeypatch):
    """TORCH_LIB / CLASSNOTE_CUDA_LIB_DIR 可用于指向 GPU 运行库目录。"""
    import jobs

    monkeypatch.delenv("TORCH_LIB", raising=False)
    monkeypatch.setenv("CLASSNOTE_CUDA_LIB_DIR", str(tmp_path))
    assert str(tmp_path) in jobs._cuda_dll_candidates()


@pytest.mark.parametrize("device", ["cpu", "cuda"])
def test_device_unavailable_reason_scenarios(monkeypatch, device):
    """便携包 / 无 GPU / 无 CUDA 运行库分别给出清晰中文原因。"""
    import jobs

    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.delenv("CLASSNOTE_PORTABLE_VARIANT", raising=False)
    monkeypatch.setattr(jobs, "_gpu_info", lambda: {"available": True, "name": "RTX Test"})
    monkeypatch.setattr(jobs, "_has_cuda_runtime", lambda: True)
    assert jobs._device_unavailable_reason(device) == ""

    monkeypatch.setenv("CLASSNOTE_CODE_ROOT", "/fake/portable")
    assert "CPU 便携包" in jobs._device_unavailable_reason("cuda")
    assert jobs._device_unavailable_reason("cpu") == ""

    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.setenv("CLASSNOTE_PORTABLE_VARIANT", "cpu")
    assert "CPU 便携包" in jobs._device_unavailable_reason("cuda")
    monkeypatch.setenv("CLASSNOTE_PORTABLE_VARIANT", "gpu")
    assert jobs._device_unavailable_reason("cuda") == ""

    monkeypatch.setattr(jobs, "_gpu_info", lambda: {"available": False})
    assert "未检测到可用 NVIDIA GPU" in jobs._device_unavailable_reason("cuda")

    monkeypatch.setattr(jobs, "_gpu_info", lambda: {"available": True})
    monkeypatch.setattr(jobs, "_has_cuda_runtime", lambda: False)
    assert "CUDA/cuDNN 运行库" in jobs._device_unavailable_reason("cuda")


def test_runtime_status_exposes_cuda_fields(tmp_path, server, monkeypatch):
    """/api/runtime 暴露 cudaRuntimeAvailable 与 gpuUnavailableReason。"""
    import jobs

    root = tmp_path / "classnote"
    root.mkdir()
    _write_project(root)
    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.delenv("CLASSNOTE_PORTABLE_VARIANT", raising=False)
    monkeypatch.setattr(jobs, "_gpu_info", lambda: {"available": True, "name": "RTX Test"})
    monkeypatch.setattr(jobs, "_system_memory_bytes", lambda: 16 * 1024 ** 3)
    monkeypatch.setattr(jobs, "_has_cuda_runtime", lambda: True)

    data = jobs.runtime_status(str(root))
    assert data["configuredDevice"] == "cuda"
    assert data["computeType"] == "int8_float16"
    assert data["gpuAvailable"] is True
    assert data["cudaRuntimeAvailable"] is True
    assert data["gpuUnavailableReason"] == ""

    monkeypatch.setattr(jobs, "_has_cuda_runtime", lambda: False)
    data = jobs.runtime_status(str(root))
    assert data["cudaRuntimeAvailable"] is False
    assert "CUDA/cuDNN 运行库" in data["gpuUnavailableReason"]

    monkeypatch.setenv("CLASSNOTE_CODE_ROOT", str(root))
    data = jobs.runtime_status(str(root))
    assert data["gpuAvailable"] is False
    assert "CPU 便携包" in data["gpuUnavailableReason"]


@pytest.mark.parametrize("compute", ["float16", "int8_float16", "bfloat16"])
def test_validate_device_choice_cpu_falls_back_to_int8(tmp_path, server, monkeypatch, compute):
    """CPU 模式下 CUDA 专用精度一律回退 int8。"""
    import jobs

    root = tmp_path / "classnote"
    root.mkdir()
    _write_project(root, device="cpu", compute=compute)
    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    assert jobs.validate_device_choice(str(root), "cpu") == ("cpu", "int8")

    monkeypatch.setattr(jobs, "_gpu_info", lambda: {"available": True})
    monkeypatch.setattr(jobs, "_has_cuda_runtime", lambda: True)
    assert jobs.validate_device_choice(str(root), "cuda") == ("cuda", compute)


def test_validate_device_choice_rejects_bad_or_unavailable(tmp_path, server, monkeypatch):
    """非法设备值与 CUDA 运行库缺失都被拒绝。"""
    import jobs

    root = tmp_path / "classnote"
    root.mkdir()
    _write_project(root)
    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.setattr(jobs, "_gpu_info", lambda: {"available": True})
    monkeypatch.setattr(jobs, "_has_cuda_runtime", lambda: False)

    with pytest.raises(ValueError, match="cpu 或 cuda"):
        jobs.validate_device_choice(str(root), "gpu")
    with pytest.raises(ValueError, match="CUDA/cuDNN 运行库"):
        jobs.validate_device_choice(str(root), "cuda")


def test_api_runtime_fields_over_http(live, server, monkeypatch):
    """HTTP /api/runtime 返回新增字段，前端可直接消费。"""
    import jobs

    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.delenv("CLASSNOTE_PORTABLE_VARIANT", raising=False)
    monkeypatch.setattr(jobs, "_gpu_info", lambda: {"available": True, "name": "RTX Test"})
    monkeypatch.setattr(jobs, "_has_cuda_runtime", lambda: False)
    status, body = _get(live, "/api/runtime")
    assert status == 200, body
    data = json.loads(body)
    assert data["cudaRuntimeAvailable"] is False
    assert "CUDA/cuDNN 运行库" in data["gpuUnavailableReason"]


def test_api_process_device_passthrough_and_rejections(live, server, monkeypatch):
    """/api/process 按 device 透传、校验拒绝时不入队；cpu 精度回退 int8。"""
    import jobs

    jobs_mod = server._jobs()
    root = Path(live["root"])
    _write_project(root)
    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.delenv("CLASSNOTE_PORTABLE_VARIANT", raising=False)
    monkeypatch.setattr(jobs_mod, "_gpu_info", lambda: {"available": True})
    monkeypatch.setattr(jobs_mod, "_has_cuda_runtime", lambda: True)
    _stub_api_preflight(monkeypatch, jobs_mod, server)

    queued = []
    monkeypatch.setattr(jobs_mod._QUEUE, "put_nowait", lambda job_id: queued.append(job_id))
    audio = root / "inbox" / "x.m4a"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"fake-audio")

    status, body = _post(live, "/api/process",
                         {"path": str(audio), "courseId": "demo", "device": "cpu"})
    assert status == 202, body
    rec = jobs_mod._JOBS[json.loads(body)["id"]]
    assert rec["_device"] == "cpu" and rec["_compute"] == "int8"

    status, body = _post(live, "/api/process",
                         {"path": str(audio), "courseId": "demo", "device": "cuda"})
    assert status == 202, body
    rec = jobs_mod._JOBS[json.loads(body)["id"]]
    assert rec["_device"] == "cuda" and rec["_compute"] == "int8_float16"

    # 不传 device 时跟随项目默认配置
    status, body = _post(live, "/api/process",
                         {"path": str(audio), "courseId": "demo"})
    assert status == 202, body
    rec = jobs_mod._JOBS[json.loads(body)["id"]]
    assert rec["_device"] == "cuda"

    monkeypatch.setattr(jobs_mod, "_has_cuda_runtime", lambda: False)
    status, body = _post(live, "/api/process",
                         {"path": str(audio), "courseId": "demo", "device": "cuda"})
    assert status == 400, body
    assert "CUDA/cuDNN 运行库" in json.loads(body)["error"]
    assert len(queued) == 3

    status, body = _post(live, "/api/process",
                         {"path": str(audio), "courseId": "demo", "device": "tpu"})
    assert status == 400, body
    assert "cpu 或 cuda" in json.loads(body)["error"]
    assert len(queued) == 3


def test_api_standalone_device_passthrough_and_temp_cleanup(live, server, monkeypatch):
    """/api/standalone 透传 device；400 时清理 .cache/uploads/ 暂存。"""
    import jobs

    jobs_mod = server._jobs()
    root = Path(live["root"])
    _write_project(root)
    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.delenv("CLASSNOTE_PORTABLE_VARIANT", raising=False)
    monkeypatch.setattr(jobs_mod, "_gpu_info", lambda: {"available": True})
    monkeypatch.setattr(jobs_mod, "_has_cuda_runtime", lambda: True)
    _stub_api_preflight(monkeypatch, jobs_mod, server)

    queued = []
    monkeypatch.setattr(jobs_mod._QUEUE, "put_nowait", lambda job_id: queued.append(job_id))
    upload_dir = root / ".cache" / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    uploaded = upload_dir / "rec.m4a"
    uploaded.write_bytes(b"fake-audio")

    status, body = _post(live, "/api/standalone",
                         {"path": str(uploaded), "device": "cpu"})
    assert status == 202, body
    rec = jobs_mod._JOBS[json.loads(body)["id"]]
    assert rec["_device"] == "cpu" and rec["_compute"] == "int8"

    # 模拟又上传了一个新暂存文件，再以不可用 CUDA 提交
    monkeypatch.setattr(jobs_mod, "_has_cuda_runtime", lambda: False)
    uploaded.write_bytes(b"fake-audio")
    status, body = _post(live, "/api/standalone",
                         {"path": str(uploaded), "device": "cuda"})
    assert status == 400, body
    assert "CUDA/cuDNN 运行库" in json.loads(body)["error"]
    assert not uploaded.exists(), "device 校验失败后应清理上传暂存"
    assert len(queued) == 1


def test_api_standalone_rejects_invalid_device_and_cleans_temp(live, server, monkeypatch):
    """非法 device 值返回 400，且清理上传暂存。"""
    import jobs

    jobs_mod = server._jobs()
    root = Path(live["root"])
    _write_project(root)
    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.delenv("CLASSNOTE_PORTABLE_VARIANT", raising=False)
    _stub_api_preflight(monkeypatch, jobs_mod, server)
    queued = []
    monkeypatch.setattr(jobs_mod._QUEUE, "put_nowait", lambda job_id: queued.append(job_id))
    upload_dir = root / ".cache" / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    uploaded = upload_dir / "bad.m4a"
    uploaded.write_bytes(b"fake-audio")

    status, body = _post(live, "/api/standalone",
                         {"path": str(uploaded), "device": "gpu"})
    assert status == 400, body
    assert "cpu 或 cuda" in json.loads(body)["error"]
    assert not uploaded.exists()
    assert queued == []


def test_frontend_per_task_device_selectors_and_request_body():
    """两个任务视图各有跟随默认/CPU/GPU 下拉，按 gpuUnavailableReason 灰显并透传 device。"""
    assert 'id="courseDevice"' in HTML
    assert 'id="standaloneDevice"' in HTML
    assert HTML.count('<option value="">跟随默认</option>') == 2
    assert 'id="standaloneDeviceNote"' in HTML
    assert "if(d.gpuUnavailableReason) return d.gpuUnavailableReason;" in HTML
    assert "for(const id of ['courseDevice','standaloneDevice','runtimeDeviceSel'])" in HTML
    assert "if(opt){opt.disabled=!!reason;" in HTML
    assert "$('courseDevice').onchange=e=>updateProcessNote();" in HTML
    assert "updateDeviceSelectors();" in HTML or "updateDeviceSelectors(d);" in HTML
    assert "if($('courseDevice').value) payload.device = $('courseDevice').value;" in HTML
    assert "if($('standaloneDevice').value) payload.device=$('standaloneDevice').value;" in HTML
