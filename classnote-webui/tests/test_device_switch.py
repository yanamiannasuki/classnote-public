# -*- coding: utf-8 -*-
"""CPU/GPU 转写设备切换回归测试（v0.1.0 后续迭代）。

覆盖：
* /api/settings/device 持久化 courses.yaml defaults.device 且保留注释与课程；
* 便携模式 / 无 GPU 拦截 cuda、非法值拦截；
* 入队时单任务 device 覆盖校验；
* transcribe.py 命令行 --device/--compute 自动匹配（CPU→int8）与 CUDA 不可用回退；
* /api/runtime 状态联动与前端设备下拉静态检查。
"""
import json
from pathlib import Path
import shutil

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


def _write_courses(root, device="cuda", compute="int8_float16"):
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


def test_set_default_device_persists_and_preserves_courses(tmp_path, server, monkeypatch):
    """切换 cpu 原子写回 courses.yaml，保留注释与课程列表，计算精度回退 int8。"""
    root = tmp_path / "classnote"
    root.mkdir()
    _write_courses(root)
    monkeypatch.setattr(server._jobs(), "_gpu_info", lambda: {"available": True})

    result = server.set_default_device(str(root), "cpu")
    assert result == {"device": "cpu", "computeType": "int8"}
    text = (root / "courses.yaml").read_text(encoding="utf-8")
    assert "device: cpu  # keep device comment" in text
    assert "whisper_model: tiny  # keep model comment" in text
    assert "id: demo" in text
    assert server._jobs()._configured_whisper_device(str(root)) == "cpu"


def test_set_default_device_cuda_with_gpu(tmp_path, server, monkeypatch):
    """有 NVIDIA GPU 时允许切回 cuda，并保持 int8_float16 精度。"""
    root = tmp_path / "classnote"
    root.mkdir()
    _write_courses(root, device="cpu")
    monkeypatch.setattr(server._jobs(), "_gpu_info",
                        lambda: {"available": True, "name": "RTX Test"})
    result = server.set_default_device(str(root), "cuda")
    assert result == {"device": "cuda", "computeType": "int8_float16"}
    assert "device: cuda" in (root / "courses.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("device", ["cuda", "CUDA"])
def test_api_settings_device_portable_rejects_cuda(live, server, monkeypatch, device):
    """便携包（CLASSNOTE_CODE_ROOT 已设置）拒绝 cuda，给出清晰中文错误。"""
    _write_courses(Path(live["root"]))
    monkeypatch.setenv("CLASSNOTE_CODE_ROOT", str(live["root"]))
    status, body = _post(live, "/api/settings/device", {"device": device})
    assert status == 400, body
    assert "CPU 便携包" in json.loads(body)["error"]
    assert "device: cuda" in (Path(live["root"]) / "courses.yaml").read_text(encoding="utf-8")


def test_api_settings_device_no_gpu_rejects_cuda(live, server, monkeypatch):
    """非便携模式但未检测到 NVIDIA GPU 时拒绝 cuda。"""
    _write_courses(Path(live["root"]))
    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.setattr(server._jobs(), "_gpu_info", lambda: {"available": False})
    status, body = _post(live, "/api/settings/device", {"device": "cuda"})
    assert status == 400, body
    assert "未检测到可用 NVIDIA GPU" in json.loads(body)["error"]


@pytest.mark.parametrize("device", ["gpu", "tpu", "mps", "", None, 123])
def test_api_settings_device_rejects_invalid(live, server, monkeypatch, device):
    """非法设备值一律 400，不改动配置。"""
    _write_courses(Path(live["root"]))
    status, body = _post(live, "/api/settings/device", {"device": device})
    assert status == 400, body
    assert "cpu 或 cuda" in json.loads(body)["error"]


def test_api_runtime_reflects_device_switch(live, server, monkeypatch):
    """切换设备后 /api/runtime 的 configuredDevice / computeType / 推荐同步更新。"""
    root = Path(live["root"])
    _write_courses(root)
    monkeypatch.setattr(server._jobs(), "_gpu_info", lambda: {"available": False})
    monkeypatch.setattr(server._jobs(), "_system_memory_bytes", lambda: 16 * 1024 ** 3)

    status, body = _post(live, "/api/settings/device", {"device": "cpu"})
    assert status == 200, body
    assert json.loads(body)["computeType"] == "int8"

    status, body = raw_request(live["port"], "GET", "/api/runtime",
                               json_post_headers(live["port"], token=live["token"]))
    assert status == 200, body
    data = json.loads(body)
    assert data["configuredDevice"] == "cpu"
    assert data["computeType"] == "int8"
    assert data["gpuAvailable"] is False
    assert data["recommendedModel"] == "small"
    assert "项目配置使用 CPU" in data["recommendationReason"]


def test_transcribe_command_device_and_compute_matching(tmp_path, server, monkeypatch):
    """CPU 强制 int8，CUDA 有 GPU 保持 int8_float16，CUDA 不可用时自动回退 CPU。"""
    jobs = server._jobs()
    root = tmp_path / "classnote"
    root.mkdir()
    _write_courses(root, device="cpu", compute="int8_float16")
    record = {"_root": str(root), "_language": "zh", "_model": "tiny",
              "_device": "cpu", "_compute": "int8",
              "_transcriptDir": str(root / "transcripts" / "demo")}

    device, compute, reason = jobs._transcribe_device_and_compute(str(root), record)
    assert (device, compute, reason) == ("cpu", "int8", "")
    cmd = jobs._transcribe_command(record, "python.exe", "src", "a.m4a", device, compute)
    assert cmd[cmd.index("--device") + 1] == "cpu"
    assert cmd[cmd.index("--compute") + 1] == "int8"
    assert cmd[cmd.index("--model") + 1] == "tiny"

    # 配置里残留 CUDA 专用精度但记录未冻结设备时仍应回退 int8
    _write_courses(root, device="cuda", compute="int8_float16")
    record.pop("_device")
    record.pop("_compute")
    device, compute, reason = jobs._transcribe_device_and_compute(str(root), record)
    assert (device, compute, reason) == ("cuda", "int8_float16", "")
    monkeypatch.setattr(jobs, "_gpu_info", lambda: {"available": False})
    device, compute, reason = jobs._transcribe_device_and_compute(str(root), record)
    assert device == "cpu" and compute == "int8" and "NVIDIA GPU" in reason
    monkeypatch.setenv("CLASSNOTE_CODE_ROOT", str(root))
    device, compute, reason = jobs._transcribe_device_and_compute(str(root), record)
    assert device == "cpu" and compute == "int8" and "CPU 便携包" in reason


def test_submit_rejects_cuda_device_override(live, server, monkeypatch):
    """单任务 device 覆盖为不可用的 cuda 时返回 400 且不入队。"""
    root = Path(live["root"])
    _write_courses(root)
    monkeypatch.delenv("CLASSNOTE_CODE_ROOT", raising=False)
    monkeypatch.setattr(server._jobs(), "_gpu_info", lambda: {"available": False})
    audio = root / "inbox" / "x.m4a"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"fake-audio")
    jobs_mod = server._jobs()
    calls = []
    monkeypatch.setattr(jobs_mod._QUEUE, "put_nowait",
                        lambda job_id: calls.append(job_id))
    monkeypatch.setattr(jobs_mod, "_validate_task_model", lambda *a, **k: "tiny")
    monkeypatch.setattr(jobs_mod, "_check_disk_space", lambda *a, **k: None)
    monkeypatch.setattr(server, "_deepseek_preflight_error", lambda *a, **k: None)
    monkeypatch.setattr(server, "_get_api_key", lambda *a, **k: ("sk-test", "测试"))
    status, body = _post(live, "/api/process",
                         {"path": str(audio), "courseId": "demo", "device": "cuda"})
    assert status == 400, body
    assert "未检测到可用 NVIDIA GPU" in json.loads(body)["error"]
    assert calls == []


def test_frontend_device_selectors_and_switch_handler():
    assert 'id="courseDevice"' in HTML
    assert 'id="standaloneDevice"' in HTML
    assert 'id="runtimeDeviceSel"' in HTML
    assert 'id="deviceStatus"' in HTML
    assert 'id="deviceReasonNote"' in HTML
    assert "function cudaDisabledReason(d)" in HTML
    assert "当前 CPU 便携包不含 CUDA" in HTML
    assert "未检测到可用 NVIDIA GPU" in HTML
    assert "fetch('/api/settings/device'" in HTML
    assert "function updateDeviceSelectors(d)" in HTML
    assert "function changeTranscribeDevice(value)" in HTML
    assert "payload.device = $('courseDevice').value;" in HTML
    assert "$('courseDevice').onchange=" in HTML
    assert "$('runtimeDeviceSel').onchange=" in HTML
