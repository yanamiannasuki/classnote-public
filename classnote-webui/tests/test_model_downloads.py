from types import SimpleNamespace
import model_downloads as downloads
import pytest


class Process:
    returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 1


def test_download_lifecycle(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "download_model.py").touch()
    monkeypatch.setattr(downloads, "_tasks", {})
    monkeypatch.setattr(downloads.subprocess, "Popen", lambda *a, **kw: Process())
    jobs = SimpleNamespace(WHISPER_MODEL_CATALOG=(
        {"id": "tiny", "minBytes": 1}, {"id": "base", "minBytes": 1}),
        _model_complete=lambda *a: False)
    safe = lambda *a: True
    assert downloads.start(str(tmp_path), "tiny", jobs, safe)["state"] == "downloading"
    with pytest.raises(ValueError):
        downloads.start(str(tmp_path), "base", jobs, safe)
    assert downloads.cancel("tiny")["state"] == "cancelled"
    assert downloads.start(str(tmp_path), "tiny", jobs, safe)["state"] == "downloading"
    downloads._tasks["tiny"]["_process"].returncode = 0
    assert downloads.status()[0]["state"] == "done"


def test_download_rejects_unsafe_path(tmp_path, monkeypatch):
    jobs = SimpleNamespace(WHISPER_MODEL_CATALOG=({"id": "tiny", "minBytes": 1},))
    with pytest.raises(ValueError, match="符号链接"):
        downloads.start(str(tmp_path), "tiny", jobs, lambda *a: False)
