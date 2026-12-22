"""Create a bounded portable data export without following links."""
import os
from pathlib import Path
import stat
import zipfile

ROOTS = ("data", "audio", "transcripts", "prompts",
         ".cache/standalone", ".cache/trash/notes")
EXTENSIONS = {".md", ".txt", ".srt", ".vtt", ".json", ".yaml", ".yml",
              ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus",
              ".mp4", ".webm", ".wma", ".amr"}


def _link(path):
    st = path.lstat()
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_reparse_tag", 0) & 0x20000000)


def export_data(root, destination):
    root = Path(root).resolve()
    count = 0
    with zipfile.ZipFile(destination, "w", allowZip64=True) as archive:
        def add(path):
            nonlocal count
            if _link(path) or not path.resolve().is_relative_to(root):
                raise ValueError("导出路径包含链接，已停止导出")
            if path.is_file():
                # Store media without recompressing it.
                compression = zipfile.ZIP_DEFLATED if path.suffix.lower() in {
                    ".md", ".txt", ".srt", ".vtt", ".json", ".yaml", ".yml"
                } else zipfile.ZIP_STORED
                archive.write(path, path.relative_to(root).as_posix(), compress_type=compression)
                count += 1

        config = root / "courses.yaml"
        if config.exists():
            add(config)
        for name in ROOTS:
            base = root / name
            # Check intermediate directories as well as the final entry.
            current = root
            for part in Path(name).parts:
                current /= part
                if current.exists() and _link(current):
                    raise ValueError("导出路径包含链接，已停止导出")
            if not base.exists():
                continue
            for folder, dirs, files in os.walk(base, followlinks=False):
                for entry in dirs:
                    if _link(Path(folder) / entry):
                        raise ValueError("导出路径包含链接，已停止导出")
                for entry in files:
                    path = Path(folder) / entry
                    if not entry.startswith(".") and path.suffix.lower() in EXTENSIONS:
                        add(path)
    return count
