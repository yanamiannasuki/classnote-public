import zipfile

import pytest

import portable_data


def test_export_is_limited_to_user_content(tmp_path):
    (tmp_path / "data" / "course" / "notes").mkdir(parents=True)
    (tmp_path / "data" / "course" / "notes" / "note.md").write_text("note", encoding="utf8")
    (tmp_path / ".cache" / "standalone" / "job").mkdir(parents=True)
    (tmp_path / ".cache" / "standalone" / "job" / "result.txt").write_text("text", encoding="utf8")
    (tmp_path / "courses.yaml").write_text("courses:", encoding="utf8")
    (tmp_path / ".env").write_text("KEY=private", encoding="utf8")
    (tmp_path / "data" / "secret.key").write_text("private", encoding="utf8")
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "model.bin").write_bytes(b"model")
    dest = tmp_path / "backup.zip"
    assert portable_data.export_data(tmp_path, dest) == 3
    with zipfile.ZipFile(dest) as archive:
        assert set(archive.namelist()) == {
            "courses.yaml", "data/course/notes/note.md", ".cache/standalone/job/result.txt"
        }


def test_export_rejects_linked_directory(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(portable_data, "_link", lambda path: path.name == "data")
    with pytest.raises(ValueError, match="链接"):
        portable_data.export_data(tmp_path, tmp_path / "backup.zip")
