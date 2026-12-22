from types import SimpleNamespace
import threading
import pytest
import model_downloads as downloads


def test_delete_protects_active_models(tmp_path, monkeypatch):
    target = tmp_path / "models" / "faster-whisper-tiny"
    target.mkdir(parents=True)
    (target / "model.bin").write_bytes(b"test")
    jobs = SimpleNamespace(
        WHISPER_MODEL_CATALOG=({"id": "tiny"},),
        _LOCK=threading.RLock(), STATE_QUEUED="queued", STATE_RUNNING="running",
        _JOBS={"a": {"state": "running", "_model": "tiny"}},
        _model_path=lambda root, model: str(target),
        _configured_whisper_model=lambda root: "tiny")
    monkeypatch.setattr(downloads, "_tasks", {})
    with pytest.raises(ValueError, match="使用"):
        downloads.delete(str(tmp_path), "tiny", jobs, lambda *a: True)
    assert target.exists()
    jobs._JOBS.clear()
    with pytest.raises(ValueError, match="链接"):
        downloads.delete(str(tmp_path), "tiny", jobs, lambda *a: False)
    assert downloads.delete(str(tmp_path), "tiny", jobs, lambda *a: True)["deleted"]
    assert not target.exists()
    with pytest.raises(ValueError):
        downloads.delete(str(tmp_path), "../data", jobs, lambda *a: True)
