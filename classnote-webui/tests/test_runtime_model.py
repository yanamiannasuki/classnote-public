# -*- coding: utf-8 -*-
"""Whisper 模型完整性、任务预检、磁盘空间与运行状态测试（模块 4）。

覆盖范围（对应「功能实施记录 · 模块 4」）
----------------------------------------
1. 模型完整性判据 `_model_complete`：`config.json` / `model.bin` /
   `tokenizer.json` 缺一不可，`vocabulary.json`
   与 `vocabulary.txt` 至少有一个；文件齐全后 `model.bin` 还要达到
   `WHISPER_MODEL_CATALOG` 里该模型的 `minBytes` 门槛。
2. 任务预检 `_validate_task_model`：未下载的模型必须**同步**抛 ValueError，
   并给出可直接复制执行的下载命令；非法模型 id 必须被拒绝；未显式传模型时
   按 `courses.yaml` 的 `defaults.whisper_model` 选择。
3. 磁盘预检 `_check_disk_space`：阈值 = max(512 MiB, 音频大小×2 + 256 MiB)，
   不足时抛 `DiskSpaceLow`；磁盘信息不可读时也要转成 `DiskSpaceLow`。
4. 智能推荐 `_recommend_model`：返回的模型必须落在目录内、原因文案非空；
   「配置 CUDA 但检测不到 NVIDIA 显卡」时必须提示配置不匹配。
5. `runtime_status`：返回 6 个模型、布尔型 `defaultModelDownloaded`、
   `diskFreeBytes`、`gpu`；全新 clone（没有 `models/` 目录）也不能崩。
6. `download_model.py`：6 个模型 id → HuggingFace 仓库 / 本地目录映射必须与
   `jobs.py` 的目录约定、`minBytes` 门槛、必需文件清单完全一致。

测试约束（与仓库其它用例一致）
------------------------------
* 不联网、不真的下载模型、不分析音频、不启动 GPU 子进程。
* 只写 pytest 的 `tmp_path`；不改实现代码，不改 `conftest.py`。
* 文件系统相关断言都用临时造的文件，结果确定，不依赖本机 GPU/内存/剩余空间
  （`runtime_status` 的硬件探测和磁盘读数在用例里被替换成固定值）。

关于「model.bin 动辄数 GB」这个难题，本文件怎么绕过去
-----------------------------------------------------
**不创建任何 GB 级文件，也不 monkeypatch `os.path.getsize`。** 具体做法：

* 完整性用例使用 `small_catalog` 夹具：复制一份
  `jobs.WHISPER_MODEL_CATALOG`，把所有 `minBytes` 改成 4096，再用 4 KiB 的
  假文件。`_model_complete` 的核心比较就是 `size >= spec["minBytes"]`，
  阈值边界（小于 / 恰好等于 / 大于）因此仍然被精确覆盖；同时 id、label、
  必需文件名等都没有变，走的是真实代码路径。
* 真实门槛本身不会被调小掩盖：`test_download_model_thresholds_and_files_match_jobs`
  逐项断言 `jobs` 目录里的 `minBytes` 与 `download_model.MODEL_MIN_BYTES`
  完全相等；`test_model_complete_with_real_catalog_rejects_tiny_model_bin`
  还在**真实目录**上验证「tiny 的 1 KiB model.bin → False」，证明 64 MiB
  的真实门槛确实生效。
* 下载器成功用例把 `download_model.MODEL_MIN_BYTES["tiny"]` 临时调小，并让假
  `snapshot_download` 只写几 KiB 假文件；真正的下载一次都没发生（用例断言
  假函数被调用、真实网络访问为 0 次）。

选择「调小 minBytes」而不是「假 `os.path.getsize`」的理由：假 `getsize`
会让所有调用方同时对着假大小做判断（`isfile` 仍为真），一旦断言层次变多就
分不清测的是真实文件系统还是假函数；调小阈值只是缩小测试数据规模，被测的
比较表达式和真实文件系统行为都不变。
"""
import os
import shutil
import sys
import types
from pathlib import Path

import pytest

import download_model as download_mod
import jobs


TESTS_DIR = Path(__file__).resolve().parent
CLASSNOTE = TESTS_DIR.parent.parent / "classnote"      # classnote-webui 的兄弟目录
REAL_SUMMARIZE = CLASSNOTE / "src" / "summarize.py"

MIB = 1024 * 1024
GIB = 1024 ** 3

# 测试里把门槛调成多少字节（只影响数据规模，不影响比较逻辑）
SMALL_MIN_BYTES = 4096

# 6 个预设模型对应的 HuggingFace 仓库（参考 faster-whisper utils.py）
EXPECTED_MODEL_REPOS = {
    "tiny": "Systran/faster-whisper-tiny",
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "large-v3": "Systran/faster-whisper-large-v3",
}


# ---------------------------------------------------------------------------
# 夹具与造文件的辅助函数
# ---------------------------------------------------------------------------

@pytest.fixture
def project(tmp_path):
    """最小可用项目根：`src/summarize.py` + `courses.yaml`（默认 tiny / cuda）。

    复制**真实的** summarize.py：`_configured_whisper_model()` 复用它里面的
    `parse_courses_yaml`，这样测到的是真实解析链路，而不是测试自己写的假解析器。

    收尾时还原 `sys.path` 和 `sys.modules["summarize"]`：`_import_summarize()`
    会往 sys.path 里插临时目录并按 `__file__` 替换同名模块，不还原的话会把
    「指向已删除 tmp 目录的路径/模块」留给后面的测试文件，制造难查的
    「单跑绿、全套红」。
    """
    assert REAL_SUMMARIZE.is_file(), "仓库结构不符合预期：缺少 %s" % REAL_SUMMARIZE
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "data").mkdir()
    shutil.copy2(REAL_SUMMARIZE, root / "src" / "summarize.py")
    _write_courses(root, whisper_model="tiny", device="cuda")

    saved_path = list(sys.path)
    saved_summarize = sys.modules.get("summarize")
    try:
        yield root
    finally:
        sys.path[:] = saved_path
        if saved_summarize is not None:
            sys.modules["summarize"] = saved_summarize
        else:
            sys.modules.pop("summarize", None)


@pytest.fixture
def small_catalog(monkeypatch):
    """把模型目录的 `minBytes` 统一调成 4096 字节（只为缩小测试数据规模）。

    模型 id、label、磁盘估算等字段保持真实值，因此 `_validate_task_model`
    的 id 校验、`runtime_status` 的 6 个模型列表走的都是真实代码路径。
    真实门槛是否漂移由两个常量一致性用例单独钉住（见模块 docstring）。
    """
    catalog = tuple(dict(spec, minBytes=SMALL_MIN_BYTES)
                    for spec in jobs.WHISPER_MODEL_CATALOG)
    monkeypatch.setattr(jobs, "WHISPER_MODEL_CATALOG", catalog)
    return catalog


@pytest.fixture
def fake_hardware(monkeypatch):
    """把 GPU / 内存 / 磁盘读数换成固定值，让 runtime_status 断言与真机无关。"""
    state = {"ram": 8 * GIB, "gpu": {"available": False}, "disk_free": 20 * GIB}
    monkeypatch.setattr(jobs, "_system_memory_bytes", lambda: state["ram"])
    monkeypatch.setattr(jobs, "_gpu_info", lambda: dict(state["gpu"]))
    monkeypatch.setattr(
        jobs, "shutil",
        types.SimpleNamespace(disk_usage=lambda _path: _fake_disk_usage(
            state["disk_free"])))
    return state


@pytest.fixture
def fake_huggingface(monkeypatch, tmp_path):
    """假 `huggingface_hub.snapshot_download`：只在 tmp 里写假文件，绝不联网。

    同时把下载器权重门槛临时调小，避免为「下载成功」这条路造 64 MiB 假文件；
    真实门槛与文件清单的一致性由 `test_download_model_thresholds_and_files_match_jobs`
    断言。`download_mod.__file__` 指向 tmp，使「不传 --out 时默认目录」也落在
    tmp 里（否则会写到真实项目目录）。
    """
    classnote_dir = tmp_path / "classnote-for-download"
    state = {
        "calls": [],
        "free": 10 * GIB,
        "weights_bytes": 8 * 1024,
        "files": ["config.json", "model.bin", "tokenizer.json",
                  "preprocessor_config.json", "vocabulary.json"],
        "project_dir": classnote_dir,
    }
    monkeypatch.setattr(download_mod, "__file__",
                        str(classnote_dir / "src" / "download_model.py"))
    monkeypatch.setattr(
        download_mod, "shutil",
        types.SimpleNamespace(disk_usage=lambda _path: _fake_disk_usage(
            state["free"])))
    min_bytes = dict(download_mod.MODEL_MIN_BYTES)
    min_bytes["tiny"] = 4096
    monkeypatch.setattr(download_mod, "MODEL_MIN_BYTES", min_bytes)

    def fake_snapshot(repo_id, local_dir, endpoint, allow_patterns):
        state["calls"].append({
            "repo_id": repo_id,
            "local_dir": local_dir,
            "endpoint": endpoint,
            "allow_patterns": list(allow_patterns),
        })
        target = Path(local_dir)
        target.mkdir(parents=True, exist_ok=True)
        for name in state["files"]:
            path = target / name
            if name == "model.bin":
                with open(path, "wb") as handle:
                    handle.truncate(state["weights_bytes"])
            else:
                path.write_text("{}", encoding="utf-8")

    monkeypatch.setitem(sys.modules,
                        "huggingface_hub",
                        types.SimpleNamespace(snapshot_download=fake_snapshot))
    return state


def _write_courses(root, whisper_model="tiny", device="cuda", language="zh"):
    """写一个结构最小的 courses.yaml（defaults + 一门演示课）。"""
    text = (
        "defaults:\n"
        "  language: %s\n"
        "  whisper_model: %s\n"
        "  device: %s\n"
        "courses:\n"
        "  - id: demo\n"
        "    data_dir: 演示课\n"
        "    name: 演示课\n"
        "    category: school\n"
        "    language: zh\n"
    ) % (language, whisper_model, device)
    (Path(root) / "courses.yaml").write_text(text, encoding="utf-8")


def _model_dir(root, model_id):
    """按被测代码的目录约定拿到模型目录（复用 `_model_path`，不另抄一份规则）。"""
    return Path(jobs._model_path(str(root), model_id))


def _write_model_files(root, model_id="tiny", model_bytes=4096, vocab="json",
                       omit=()):
    """按真实文件名造一份模型目录。

    `model_bytes` 用 `truncate` 设置逻辑大小（不写真实内容，几 KiB 级）。
    默认 4096 字节：配合 `small_catalog` 恰好是「完整」；需要不完整场景时
    显式传更小的 `model_bytes`，或通过 `omit` 删掉某个文件。
    """
    path = _model_dir(root, model_id)
    path.mkdir(parents=True, exist_ok=True)
    names = ["config.json", "model.bin", "tokenizer.json",
             "preprocessor_config.json"]
    names.append("vocabulary.json" if vocab == "json" else "vocabulary.txt")
    for name in names:
        (path / name).write_text("{}", encoding="utf-8")
    with open(path / "model.bin", "wb") as handle:
        handle.truncate(model_bytes)

    for name in omit:
        target = path / ("vocabulary.json" if name == "vocabulary" else name)
        if target.exists():
            target.unlink()
    return path


def _write_bytes_file(path, size):
    """造一个指定逻辑大小的文件（truncate，不实际写内容）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.truncate(size)
    return path


def _fake_disk_usage(free_bytes):
    """`shutil.disk_usage()` 的返回值替身：只需要 free 字段。"""
    return types.SimpleNamespace(total=free_bytes * 4,
                                 used=free_bytes * 3,
                                 free=free_bytes)


def _catalog_ids():
    return [spec["id"] for spec in jobs.WHISPER_MODEL_CATALOG]


# ---------------------------------------------------------------------------
# 1. 模型完整性判据
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("missing", [
    "config.json",
    "model.bin",
    "tokenizer.json",
    "vocabulary",              # vocabulary.json / vocabulary.txt 都没有
])
def test_model_complete_false_when_any_required_file_missing(
        project, small_catalog, missing):
    """只要缺任意一类必需文件就是 False（同一份文件齐全时先断言为 True）。

    先确认「齐全 → True」，再删一个文件，才能证明 False 确实是**缺文件**
    导致的，而不是 model.bin 太小或其它原因。
    """
    model_path = _write_model_files(project)
    assert jobs._model_complete(model_path, "tiny") is True

    target = model_path / ("vocabulary.json" if missing == "vocabulary"
                           else missing)
    assert target.is_file(), "测试前提：待删除文件应当存在"
    target.unlink()
    assert jobs._model_complete(model_path, "tiny") is False


@pytest.mark.parametrize("vocab", ["json", "txt"])
def test_model_complete_accepts_either_vocabulary_variant(
        project, small_catalog, vocab):
    """词表文件 vocabulary.json / vocabulary.txt 有一个就算齐。"""
    model_id = "tiny" if vocab == "json" else "base"   # 用不同模型避免文件残留
    model_path = _write_model_files(project, model_id=model_id, vocab=vocab)
    vocab_name = "vocabulary.json" if vocab == "json" else "vocabulary.txt"
    other_name = "vocabulary.txt" if vocab == "json" else "vocabulary.json"
    assert (model_path / vocab_name).is_file()
    assert not (model_path / other_name).exists()
    assert jobs._model_complete(model_path, model_id) is True


def test_model_complete_enforces_min_bytes_boundary(project, small_catalog):
    """model.bin 必须 >= minBytes：0 字节/小 1 字节为假，恰好相等/多 1 字节为真。"""
    model_path = _write_model_files(project, model_bytes=0)
    assert jobs._model_complete(model_path, "tiny") is False

    model_path = _write_model_files(project, model_bytes=SMALL_MIN_BYTES - 1)
    assert jobs._model_complete(model_path, "tiny") is False

    model_path = _write_model_files(project, model_bytes=SMALL_MIN_BYTES)
    assert jobs._model_complete(model_path, "tiny") is True

    model_path = _write_model_files(project, model_bytes=SMALL_MIN_BYTES + 1)
    assert jobs._model_complete(model_path, "tiny") is True


def test_model_complete_with_real_catalog_rejects_tiny_model_bin(project):
    """不调小门槛：真实 tiny 要求 model.bin >= 64 MiB，1 KiB 必须判不完整。

    这条用例保证上面 `small_catalog` 的做法没有把「真实门槛」测丢。
    """
    tiny = next(spec for spec in jobs.WHISPER_MODEL_CATALOG
                if spec["id"] == "tiny")
    assert tiny["minBytes"] == 64 * MIB

    model_path = _write_model_files(project, model_bytes=1024)
    assert jobs._model_complete(model_path, "tiny") is False


def test_model_complete_skips_size_threshold_for_unknown_model_id(project):
    """model_id 不在目录里（用户自建模型目录）时只查文件齐全，不猜大小门槛。

    `runtime_status()` 对配置里的自定义默认模型走的就是这条分支：官方门槛
    未知，只能判断「必需文件在不在」，不能因为大小未知就一律报未下载。
    """
    model_path = _write_model_files(project, model_bytes=1)
    assert jobs._model_complete(model_path, None) is True
    assert jobs._model_complete(model_path, "my-own-model") is True
    # 但同一份文件按官方 tiny 的标准衡量就是不完整的
    assert jobs._model_complete(model_path, "tiny") is False


def test_model_complete_false_when_directory_missing(tmp_path):
    """目录不存在时返回 False，不能抛异常（全新 clone 的常态）。"""
    assert jobs._model_complete(tmp_path / "models" / "faster-whisper-tiny",
                                "tiny") is False


# ---------------------------------------------------------------------------
# 2. 任务预检：未下载 / 非法 id / 配置默认值
# ---------------------------------------------------------------------------

def test_validate_task_model_rejects_undownloaded_model_with_command(project):
    """未下载模型同步抛 ValueError，错误里带可直接复制执行的下载命令。"""
    with pytest.raises(ValueError) as excinfo:
        jobs._validate_task_model(str(project), "large-v3")
    message = str(excinfo.value)
    assert "尚未完整下载" in message, message
    assert "src/download_model.py" in message, message
    assert ".venv/Scripts/python.exe" in message, message
    assert "--model large-v3" in message, message

    # 不传 model 时按 courses.yaml 默认值（tiny）判断，命令里应是 tiny
    with pytest.raises(ValueError) as excinfo:
        jobs._validate_task_model(str(project), None)
    assert "--model tiny" in str(excinfo.value)


def test_validate_task_model_rejects_unknown_model_id(project, small_catalog):
    """非法模型 id 必须报错，不能悄悄回退到已下载的默认模型。"""
    _write_model_files(project)     # 默认 tiny 完整，确保失败原因只能是 id 非法
    with pytest.raises(ValueError) as excinfo:
        jobs._validate_task_model(str(project), "large-v9")
    message = str(excinfo.value)
    assert "不在支持列表" in message, message
    assert "download_model.py" not in message, \
        "非法 id 不该给出下载命令（没有这个模型可下）"


def test_validate_task_model_uses_configured_default_and_explicit_override(
        project, small_catalog):
    """已配置默认模型时按配置选择；显式传入已下载模型时以显式为准。"""
    # 配置默认 tiny（fixture 已写），但只下载 base：显式传 base 应通过
    _write_model_files(project, model_id="base")
    assert jobs._validate_task_model(str(project), "base") == "base"

    # 把配置改成 base 后，不传 model 应选 base
    _write_courses(project, whisper_model="base", device="cuda")
    assert jobs._validate_task_model(str(project), None) == "base"

    # tiny 也完整时，显式 tiny 覆盖默认 base
    _write_model_files(project, model_id="tiny")
    assert jobs._validate_task_model(str(project), "tiny") == "tiny"


def test_configured_whisper_model_reads_defaults_and_falls_back(project):
    """courses.yaml 的 whisper_model / device 被读取；缺配置时回退 large-v3 / cuda。"""
    assert jobs._configured_whisper_model(str(project)) == "tiny"
    assert jobs._configured_whisper_device(str(project)) == "cuda"

    _write_courses(project, whisper_model="small", device="cpu")
    assert jobs._configured_whisper_model(str(project)) == "small"
    assert jobs._configured_whisper_device(str(project)) == "cpu"

    (project / "courses.yaml").unlink()
    assert jobs._configured_whisper_model(str(project)) == "large-v3"
    assert jobs._configured_whisper_device(str(project)) == "cuda"


# ---------------------------------------------------------------------------
# 3. 磁盘空间预检
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("free_bytes, should_raise", [
    (512 * MIB - 1, True),
    (512 * MIB, False),          # free == required 不算不足（实现用严格小于）
    (512 * MIB + 1, False),
])
def test_check_disk_space_floor_is_512_mib(project, monkeypatch,
                                           free_bytes, should_raise):
    """小音频时门槛是 512 MiB 硬下限（不是 256 MiB）：边界按字节精确判断。"""
    audio = _write_bytes_file(project / "audio" / "a.m4a", 1024)
    monkeypatch.setattr(
        jobs, "shutil",
        types.SimpleNamespace(disk_usage=lambda _path: _fake_disk_usage(
            free_bytes)))

    if should_raise:
        with pytest.raises(jobs.DiskSpaceLow) as excinfo:
            jobs._check_disk_space(str(project), str(audio))
        message = str(excinfo.value)
        assert "磁盘空间不足" in message, message
        # 单位与换算：(512 MiB - 1) / 1024^3 和 512 MiB / 1024^3 都显示 0.5 GB
        assert message.count("0.5 GB") == 2, message
    else:
        jobs._check_disk_space(str(project), str(audio))   # 不应抛异常


@pytest.mark.parametrize("free_bytes, should_raise", [
    (2 * 300 * MIB + 256 * MIB - 1, True),
    (2 * 300 * MIB + 256 * MIB, False),
])
def test_check_disk_space_scales_with_audio_size(project, monkeypatch,
                                                 free_bytes, should_raise):
    """音频较大时门槛变成 音频×2 + 256 MiB（300 MiB 音频 → 856 MiB）。

    只把 `os.path.getsize` 对目标音频换成固定值（避免真的写 300 MiB 文件），
    磁盘可用空间也单独构造；两边都是确定数字，不碰运气。
    """
    audio = _write_bytes_file(project / "audio" / "big.m4a", 1024)
    audio_bytes = 300 * MIB
    real_getsize = os.path.getsize

    def fake_getsize(path):
        if os.path.abspath(str(path)) == os.path.abspath(str(audio)):
            return audio_bytes
        return real_getsize(path)

    monkeypatch.setattr(os.path, "getsize", fake_getsize)
    monkeypatch.setattr(
        jobs, "shutil",
        types.SimpleNamespace(disk_usage=lambda _path: _fake_disk_usage(
            free_bytes)))

    if should_raise:
        with pytest.raises(jobs.DiskSpaceLow) as excinfo:
            jobs._check_disk_space(str(project), str(audio))
        assert "磁盘空间不足" in str(excinfo.value)
    else:
        jobs._check_disk_space(str(project), str(audio))


def test_check_disk_space_wraps_unreadable_disk_info(project, monkeypatch):
    """磁盘信息读不到时转成 DiskSpaceLow（任务创建阶段明确报错，而不是崩溃）。"""
    audio = _write_bytes_file(project / "audio" / "a.m4a", 1024)

    def boom(_path):
        raise OSError("disk_usage 不可用")

    monkeypatch.setattr(jobs, "shutil",
                        types.SimpleNamespace(disk_usage=boom))
    with pytest.raises(jobs.DiskSpaceLow) as excinfo:
        jobs._check_disk_space(str(project), str(audio))
    assert "无法检查项目磁盘空间" in str(excinfo.value)


def test_check_disk_space_wraps_missing_audio(project):
    """音频文件不存在时同样给出磁盘预检错误，不把 OSError 泄漏给上层。"""
    with pytest.raises(jobs.DiskSpaceLow) as excinfo:
        jobs._check_disk_space(
            str(project), str(project / "audio" / "not-exist.m4a"))
    assert "无法检查项目磁盘空间" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4. 智能推荐
# ---------------------------------------------------------------------------

def test_recommend_model_cuda_without_gpu_hints_config_mismatch():
    """配置 CUDA 但检测不到 GPU：返回目录内模型，原因里明确提示 CPU/CUDA 不匹配。"""
    recommended, reason = jobs._recommend_model(
        4 * GIB, {"available": False}, "cuda")
    assert recommended in _catalog_ids()
    assert reason and isinstance(reason, str)
    assert "未检测到" in reason, reason
    assert "CUDA" in reason, reason
    assert "CPU" in reason, reason


def test_recommend_model_high_memory_with_gpu():
    """检测到 GPU 时走显存分支，原因文案应说明是根据 NVIDIA 显卡/显存推荐。"""
    recommended, reason = jobs._recommend_model(
        32 * GIB,
        {"available": True, "name": "Fake GPU",
         "memoryTotalBytes": 24 * GIB, "memoryFreeBytes": 10 * GIB},
        "cuda")
    assert recommended in _catalog_ids()
    assert reason and isinstance(reason, str)
    assert "NVIDIA" in reason or "显存" in reason, reason
    assert "未检测到" not in reason, "有 GPU 时不该再提示配置不匹配"


@pytest.mark.parametrize("free_bytes, total_bytes, expected", [
    # 用 free 明显小于 total 的输入，防止实现误把 memory.total 当成可用显存
    (6 * GIB, 24 * GIB, "large-v3-turbo"),
    (3 * GIB, 24 * GIB, "small"),
    (1 * GIB, 12 * GIB, "base"),
])
def test_recommend_model_uses_free_vram_not_total(free_bytes, total_bytes,
                                                  expected):
    """显卡分支按「可用显存」分档（8/5/2 GiB 阈值），不是按总显存。"""
    recommended, reason = jobs._recommend_model(
        16 * GIB,
        {"available": True, "memoryTotalBytes": total_bytes,
         "memoryFreeBytes": free_bytes},
        "cuda")
    assert recommended == expected, reason
    assert recommended in _catalog_ids()
    assert reason and isinstance(reason, str)


@pytest.mark.parametrize("ram_bytes, expected", [
    (4 * GIB, "tiny"),
    (6 * GIB, "base"),
    (12 * GIB, "small"),
    (24 * GIB, "medium"),
    (None, "tiny"),              # 内存读不到时也要给出稳妥的 CPU 起点
])
def test_recommend_model_cpu_ram_tiers(ram_bytes, expected):
    """无 GPU 时按总内存分档（6/12/24 GiB 阈值），且模型必须在目录内。"""
    recommended, reason = jobs._recommend_model(
        ram_bytes, {"available": False}, "cuda")
    assert recommended == expected, reason
    assert recommended in _catalog_ids()
    assert reason and isinstance(reason, str)
    # 项目配置 CUDA 却走 CPU 分支时，必须提示配置不匹配
    assert "CUDA" in reason and "未检测到" in reason, reason


def test_recommend_model_cpu_config_uses_cpu_branch():
    """配置 device=cpu 时即使有 GPU 也走 CPU 分支，原因应声明是按 CPU 推荐。"""
    recommended, reason = jobs._recommend_model(
        8 * GIB,
        {"available": True, "memoryFreeBytes": 10 * GIB},
        "cpu")
    assert recommended in _catalog_ids()
    assert reason.startswith("项目配置使用 CPU"), reason
    assert "未检测到" not in reason, "CPU 配置不是「配置不匹配」，不该那样提示"


# ---------------------------------------------------------------------------
# 5. runtime_status 返回结构
# ---------------------------------------------------------------------------

def test_runtime_status_structure_without_models_dir(project, fake_hardware):
    """全新 clone（没有 models/ 目录）也必须返回完整结构，不能崩。"""
    assert not (project / "models").exists(), "测试前提：models/ 目录不存在"

    status = jobs.runtime_status(str(project))

    assert isinstance(status, dict)
    models = status["models"]
    assert len(models) == 6
    assert [item["id"] for item in models] == _catalog_ids()
    for item, spec in zip(models, jobs.WHISPER_MODEL_CATALOG):
        assert item["downloaded"] is False, "没有 models/ 时不能报已下载"
        # 目录里的展示字段要原样带出来，前端靠它们显示体积/资源需求
        for key in ("label", "minBytes", "diskEstimate", "resource", "quality"):
            assert item[key] == spec[key]

    assert status["defaultModel"] == "tiny"
    assert status["defaultModelDownloaded"] is False
    assert isinstance(status["defaultModelDownloaded"], bool)
    assert status["diskFreeBytes"] == 20 * GIB
    assert isinstance(status["diskFreeBytes"], int)
    assert status["diskLow"] is False
    assert status["gpu"] == {"available": False}
    assert status["configuredDevice"] == "cuda"
    assert status["recommendedModel"] in _catalog_ids()
    assert status["recommendationReason"]
    assert status["systemMemoryBytes"] == 8 * GIB
    assert isinstance(status["cpuLogicalCount"], int)


def test_runtime_status_reports_downloaded_default_and_disk_low(
        project, small_catalog, fake_hardware):
    """默认模型齐全时 defaultModelDownloaded 为真；磁盘 < 8 GiB 时 diskLow 为真。"""
    _write_model_files(project, model_id="tiny")
    fake_hardware["disk_free"] = 4 * GIB

    status = jobs.runtime_status(str(project))
    downloaded = {item["id"]: item["downloaded"] for item in status["models"]}
    assert downloaded["tiny"] is True
    assert downloaded["large-v3"] is False
    assert status["defaultModelDownloaded"] is True
    assert status["diskFreeBytes"] == 4 * GIB
    assert status["diskLow"] is True

    # 恰好 8 GiB 不算「低」（实现用严格小于 8 GiB）
    fake_hardware["disk_free"] = 8 * GIB
    status = jobs.runtime_status(str(project))
    assert status["diskFreeBytes"] == 8 * GIB
    assert status["diskLow"] is False


def test_runtime_status_tolerates_non_project_root(tmp_path, fake_hardware):
    """连 courses.yaml / src 都没有的目录：回退默认模型，仍然不崩。"""
    root = tmp_path / "empty"
    root.mkdir()

    status = jobs.runtime_status(str(root))

    assert status["defaultModel"] == "large-v3"
    assert status["defaultModelDownloaded"] is False
    assert len(status["models"]) == 6
    assert all(item["downloaded"] is False for item in status["models"])
    assert isinstance(status["diskFreeBytes"], int)
    assert status["gpu"] == {"available": False}


# ---------------------------------------------------------------------------
# 5b. 硬件探测的兜底路径（不真的调用 nvidia-smi）
# ---------------------------------------------------------------------------

def test_system_memory_bytes_returns_positive_total():
    """Windows 上总内存必须是个合理正数（失败时返回 None，而不是 0）。"""
    value = jobs._system_memory_bytes()
    if os.name != "nt":
        assert value is None
        return
    assert isinstance(value, int)
    assert value > 0
    assert value >= GIB and value < 16 * 1024 * GIB


def test_gpu_info_parses_nvidia_smi_mib_output(monkeypatch):
    """nvidia-smi 输出里的 MiB 数值必须换算成字节（×1024×1024）。"""
    if os.name != "nt":
        pytest.skip("nvidia-smi 探测只在 Windows 分支启用")

    def fake_run(_cmd, stdout, stderr, timeout, check, creationflags):
        stdout.write(b"Fake GPU, 12288, 10240\n")
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(jobs, "_GPU_CACHE",
                        {"checkedAt": 0, "value": {"available": False}})
    monkeypatch.setattr(
        jobs, "subprocess",
        types.SimpleNamespace(DEVNULL=object(),
                              CREATE_NO_WINDOW=0,
                              TimeoutExpired=TimeoutError,
                              run=fake_run))

    info = jobs._gpu_info()

    assert info["available"] is True
    assert info["name"] == "Fake GPU"
    assert info["memoryTotalBytes"] == 12288 * MIB
    assert info["memoryFreeBytes"] == 10240 * MIB


def test_gpu_info_returns_unavailable_when_probe_fails(monkeypatch):
    """nvidia-smi 不存在/超时/输出异常时只能返回 available=False，不能崩。"""
    if os.name != "nt":
        pytest.skip("nvidia-smi 探测只在 Windows 分支启用")

    def boom(*_args, **_kwargs):
        raise OSError("nvidia-smi 不存在")

    monkeypatch.setattr(jobs, "_GPU_CACHE",
                        {"checkedAt": 0, "value": {"available": False}})
    monkeypatch.setattr(
        jobs, "subprocess",
        types.SimpleNamespace(DEVNULL=object(),
                              CREATE_NO_WINDOW=0,
                              TimeoutExpired=TimeoutError,
                              run=boom))

    assert jobs._gpu_info() == {"available": False}


# ---------------------------------------------------------------------------
# 6. 下载映射 / 目录约定
# ---------------------------------------------------------------------------

def test_download_model_repo_mapping_matches_catalog():
    """6 个模型 id ↔ HuggingFace 仓库映射必须完全正确（turbo 是独立仓库）。"""
    assert set(download_mod.MODEL_REPOS) == set(_catalog_ids())
    assert download_mod.MODEL_REPOS == EXPECTED_MODEL_REPOS
    assert download_mod.MODEL_REPOS["large-v3-turbo"].startswith(
        "mobiuslabsgmbh/")


def test_download_model_thresholds_and_files_match_jobs():
    """下载器与 jobs 的模型预检必须用同一套门槛和必需文件清单。"""
    catalog = {spec["id"]: spec for spec in jobs.WHISPER_MODEL_CATALOG}
    assert set(download_mod.MODEL_MIN_BYTES) == set(catalog)
    for model_id, spec in catalog.items():
        assert download_mod.MODEL_MIN_BYTES[model_id] == spec["minBytes"], \
            "模型 %s 的门槛在两处不一致" % model_id

    # 旧模型可缺少预处理配置，v3 模型需要它。
    assert list(download_mod.MODEL_FILES[:3]) == list(
        jobs._MODEL_REQUIRED_FILES)
    assert set(download_mod.MODEL_FILES) == set(
        jobs._MODEL_REQUIRED_FILES) | {"preprocessor_config.json", "vocabulary.json", "vocabulary.txt"}


def test_model_path_directory_convention(project):
    """jobs 找模型的目录 = models/faster-whisper-<id>，与下载器默认目标一致。"""
    tiny_dir = project / "models" / "faster-whisper-tiny"
    assert Path(jobs._model_path(str(project), "tiny")) == tiny_dir
    # 不传 id 时用 courses.yaml 的默认模型（fixture 里是 tiny）
    assert Path(jobs._model_path(str(project), None)) == tiny_dir

    # 自建模型：绝对路径原样返回，带分隔符的相对路径按项目根解析
    absolute = project / "custom-models" / "my-model"
    assert Path(jobs._model_path(str(project), str(absolute))) == absolute
    assert Path(jobs._model_path(str(project), "custom-models/my-model")) == \
        project / "custom-models" / "my-model"


def test_download_model_size_uses_expected_repo_and_directory(fake_huggingface):
    """`--model tiny` 应下载 Systran/faster-whisper-tiny 到 models/faster-whisper-tiny。"""
    returncode = download_mod.download_model_size("tiny", None)

    assert returncode == 0
    assert len(fake_huggingface["calls"]) == 1, "应当只调用一次 snapshot_download"
    call = fake_huggingface["calls"][0]
    assert call["repo_id"] == "Systran/faster-whisper-tiny"
    expected_dir = (fake_huggingface["project_dir"] / "models"
                    / "faster-whisper-tiny")
    assert Path(call["local_dir"]) == expected_dir
    assert call["endpoint"] == download_mod.HF_ENDPOINT
    assert call["allow_patterns"] == download_mod.MODEL_FILES
    for name in ("config.json", "model.bin", "tokenizer.json",
                 "preprocessor_config.json", "vocabulary.json"):
        assert (expected_dir / name).is_file(), "下载后缺少 %s" % name


def test_download_model_size_reports_incomplete_download(fake_huggingface,
                                                         capsys):
    """下载后必需文件缺失必须返回 1，而不是谎报成功。"""
    fake_huggingface["files"] = ["config.json", "tokenizer.json"]

    returncode = download_mod.download_model_size("tiny", None)

    assert returncode == 1
    output = capsys.readouterr().out
    assert "required model files are missing" in output, output


def test_tiny_without_preprocessor_is_usable(fake_huggingface, project, small_catalog):
    # The upstream tiny repository contains vocabulary.txt and no preprocessor file.
    fake_huggingface["files"] = ["config.json", "model.bin", "tokenizer.json", "vocabulary.txt"]
    target = Path(project) / "models" / "faster-whisper-tiny"
    assert download_mod.download_model_size("tiny", str(target)) == 0
    assert jobs._model_complete(target, "tiny")
    assert not jobs._model_complete(target, "large-v3")


def test_download_model_size_reports_undersized_weights(fake_huggingface,
                                                        capsys):
    """必需文件都在但 model.bin 小于门槛 → 返回 1（防止半截文件被当成完整）。"""
    fake_huggingface["weights_bytes"] = 1024    # 小于夹具里调小后的 4096

    returncode = download_mod.download_model_size("tiny", None)

    assert returncode == 1
    output = capsys.readouterr().out
    assert "smaller than expected" in output, output


def test_download_model_size_stops_before_download_when_disk_low(fake_huggingface,
                                                                 capsys):
    """磁盘空间不够时在下载前就返回 3，并且绝不触发 snapshot_download。"""
    fake_huggingface["free"] = 0

    returncode = download_mod.download_model_size("tiny", None)

    assert returncode == 3
    assert fake_huggingface["calls"] == []
    output = capsys.readouterr().out
    assert "not enough free disk space" in output, output
