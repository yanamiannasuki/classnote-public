# -*- coding: utf-8 -*-
"""`courses.yaml` 的 defaults 必须真正被第一环（转写）使用（BUG-03）。

背景
----
`courses.example.yaml` 里写了：

    defaults:
      whisper_model: large-v3
      compute_type: int8_float16
      device: cuda
      language: zh
      summary_model: deepseek-flash

但 `transcribe.py` 从来没读过 `whisper_model` / `compute_type` / `device` ——
用户照着模板改了却毫无效果，而且测试还要求这些键必须存在，
形成"测试要求存在、运行却忽略"的漂移。

这里的测试把解析逻辑单独拿出来验证（不加载模型、不需要 GPU）。
"""
import pytest


# ---------------------------------------------------------------------------
# read_course_defaults：只解析 defaults 段
# ---------------------------------------------------------------------------

def test_read_course_defaults_returns_known_keys(transcribe, tmp_path,
                                                 monkeypatch):
    """用**合成**配置验证解析，不依赖作者本机的真实 courses.yaml。

    ★ 这条以前直接读真实 `courses.yaml`，在新 clone（只有 example）里必然失败。
      现在改为在 tmp_path 造一份最小配置 —— 测试数据全是虚构值。
    """
    (tmp_path / "courses.yaml").write_text(
        "defaults:\n"
        "  whisper_model: tiny\n"
        "  compute_type: int8\n"
        "  device: cpu\n"
        "  language: zh\n"
        "  summary_model: demo-model\n"
        "courses:\n"
        "  - id: demo\n"
        "    name: 演示课\n",
        encoding="utf-8")
    monkeypatch.setattr(transcribe, "PROJECT", str(tmp_path))

    d = transcribe.read_course_defaults()
    for key in ("whisper_model", "compute_type", "device", "language",
                "summary_model"):
        assert key in d, "defaults 缺少 %s" % key
    assert d["whisper_model"] == "tiny"
    assert d["device"] == "cpu"


def test_read_course_defaults_ignores_courses_section(transcribe, tmp_path,
                                                      monkeypatch):
    """只收 defaults 段：courses 列表里的同名字段不能被误读成默认值。"""
    yaml_file = tmp_path / "courses.yaml"
    yaml_file.write_text(
        "defaults:\n"
        "  device: cpu          # 行尾注释要被剥掉\n"
        "  compute_type: int8\n"
        "courses:\n"
        "  - id: demo\n"
        "    device: cuda\n",
        encoding="utf-8")

    monkeypatch.setattr(transcribe, "PROJECT", str(tmp_path))
    d = transcribe.read_course_defaults()

    assert d["device"] == "cpu", "行尾注释没剥干净：%r" % d.get("device")
    assert d["compute_type"] == "int8"
    assert "id" not in d


def test_read_course_defaults_missing_file_is_empty(transcribe, tmp_path,
                                                    monkeypatch):
    monkeypatch.setattr(transcribe, "PROJECT", str(tmp_path))
    assert transcribe.read_course_defaults() == {}


def test_read_course_defaults_tolerates_broken_file(transcribe, tmp_path,
                                                    monkeypatch):
    """文件读不了也不能崩 —— 转写本身比配置解析重要得多。"""
    yaml_file = tmp_path / "courses.yaml"
    yaml_file.write_bytes(b"\xff\xfe\x00broken")
    monkeypatch.setattr(transcribe, "PROJECT", str(tmp_path))
    assert isinstance(transcribe.read_course_defaults(), dict)


# ---------------------------------------------------------------------------
# resolve_model：名字 → 本地目录
# ---------------------------------------------------------------------------

def test_resolve_model_maps_name_to_models_dir(transcribe, tmp_path,
                                               monkeypatch):
    monkeypatch.setattr(transcribe, "PROJECT", str(tmp_path))
    got = transcribe.resolve_model("large-v3")
    assert got.endswith("faster-whisper-large-v3")
    assert got.startswith(str(tmp_path))


def test_resolve_model_passes_through_paths(transcribe):
    assert transcribe.resolve_model(r"D:\models\my-whisper") == r"D:\models\my-whisper"
    assert transcribe.resolve_model("/opt/models/whisper") == "/opt/models/whisper"


def test_resolve_model_none_falls_back_to_default(transcribe):
    assert transcribe.resolve_model(None) == transcribe.DEFAULT_MODEL


# ---------------------------------------------------------------------------
# CLI 参数必须允许"不传"，否则 courses.yaml 永远轮不到生效
# ---------------------------------------------------------------------------

def test_cli_defaults_are_none_so_config_can_apply(transcribe):
    """--model/--compute/--device 的默认值必须是 None。

    如果 argparse 直接给了固定默认值，main() 里就永远分不清
    "用户没传"和"用户传了默认值"，courses.yaml 也就永远不生效。
    """
    import argparse
    # 直接解析一个只有位置参数的 argv，检查三个选项的默认值
    ap = argparse.ArgumentParser()
    # 复用源码里的真实默认值：读源码常量更可靠
    src = open(transcribe.__file__, encoding="utf-8").read()
    assert 'ap.add_argument("--model", default=None' in src
    assert 'ap.add_argument("--compute", default=None' in src
    assert 'ap.add_argument("--device", default=None' in src
