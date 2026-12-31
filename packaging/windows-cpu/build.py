"""Build a Windows x64 CPU portable directory from verified local inputs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
NOTICES = HERE / "third-party-notices"
ROOT_PROGRAM_FILES = (
    "bootstrap.py",
    "启动 Classnote.vbs",
    "创建桌面快捷方式.vbs",
    "LICENSE",
    "使用说明.md",
    "第三方组件说明.md",
    "第三方依赖.lock",
)
INPUTS = {
    "python-3.14.7-embed-amd64.zip": "d297e5ff019966817ad8502465176139f2d3d840fa4ed84b13bed399a6ab1f15",
    "ffmpeg-9.0.2-essentials_build.zip": "60f467265b1e312373dbcd92200c2618a74850f98d3d078e94296bb3fa2047ba",
}


def verify(path, expected):
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise ValueError("SHA256 mismatch: " + path.name)


def unpack(path, target):
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            dest = (target / item.filename).resolve()
            if not dest.is_relative_to(target.resolve()):
                raise ValueError("Unsafe archive entry: " + item.filename)
        archive.extractall(target)


def build(cache, output):
    if sys.platform != "win32" or sys.version_info[:2] != (3, 14) or platform.machine().lower() not in ("amd64", "x86_64"):
        raise RuntimeError("Build with Windows x64 Python 3.14 and pip")
    if output.exists():
        raise FileExistsError("Output already exists; choose a new directory: " + str(output))
    for name, digest in INPUTS.items():
        verify(cache / name, digest)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Temporary directory belongs to this build only.
    with tempfile.TemporaryDirectory(prefix="classnote-build-", dir=output.parent) as temp:
        stage = Path(temp) / "Classnote-CPU"
        runtime = stage / "runtime" / "python"
        unpack(cache / "python-3.14.7-embed-amd64.zip", runtime)
        with zipfile.ZipFile(cache / "ffmpeg-9.0.2-essentials_build.zip") as archive:
            for name in ("bin/ffmpeg.exe", "bin/ffprobe.exe", "LICENSE", "README.txt"):
                matches = [x for x in archive.namelist() if x.endswith("/" + name)]
                if len(matches) != 1:
                    raise ValueError("Missing or ambiguous FFmpeg file: " + name)
                dest = stage / "tools" / "ffmpeg" / Path(name).name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(matches[0]) as src, dest.open("wb") as out:
                    shutil.copyfileobj(src, out)
        site = runtime / "Lib" / "site-packages"
        subprocess.run([
            sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
            "--no-index", "--find-links", str(cache / "wheels"), "--require-hashes",
            "--no-compile", "--target", str(site), "-r", str(HERE / "requirements.lock"),
        ], check=True)
        # This build targets CPU-only inference. ctranslate2/__init__.py loads
        # every DLL in its package directory, but ctranslate2.dll and its
        # extension module do not import cudnn64_9.dll and CPU inference does
        # not use it. Drop the GPU-only NVIDIA cuDNN loader so the portable
        # package does not redistribute a proprietary binary.
        cudnn = site / "ctranslate2" / "cudnn64_9.dll"
        if cudnn.is_file():
            cudnn.unlink()
            print("Excluded NVIDIA cuDNN binary from CPU portable build:", cudnn.name)
        else:
            print("NVIDIA cuDNN binary not present in ctranslate2 wheel; nothing to remove")
        leftovers = list(site.rglob("cudnn64_9.dll"))
        if leftovers:
            raise RuntimeError("NVIDIA cuDNN binary remains in portable build: " + str(leftovers))
        (runtime / "python314._pth").write_text(
            "python314.zip\n.\nLib\\site-packages\n..\\..\\app\\classnote\\src\n"
            "..\\..\\app\\classnote-webui\nimport site\n", encoding="utf-8")
        app = stage / "app"
        # Include tracked source only. Never package local courses, prompts or recordings.
        tracked = subprocess.check_output(
            ["git", "ls-files", "-z", "--", "classnote/src"], cwd=ROOT).decode("utf-8")
        for name in tracked.split("\0"):
            if not name or not name.endswith(".py"):
                continue
            dest = app / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, dest)
        for name in ("prompts/base.md", "prompts/courses/_template.md"):
            dest = app / "classnote" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / "classnote" / name, dest)
        web = app / "classnote-webui"
        web.mkdir(parents=True)
        for name in ("server.py", "jobs.py", "gpu_addon.py", "model_downloads.py", "portable_paths.py", "portable_data.py",
                     "secrets_store.py", "index.html", "icon.ico", "favicon.png"):
            shutil.copy2(ROOT / "classnote-webui" / name, web / name)
        for name in ("bootstrap.py", "启动 Classnote.vbs", "创建桌面快捷方式.vbs", "卸载辅助.vbs", "使用说明.md"):
            shutil.copy2(HERE / name, stage / name)
        (stage / "uninstall.ps1").write_text(
            (HERE / "uninstall.ps1").read_text(encoding="utf-8-sig"), encoding="utf-8-sig")
        shutil.copy2(ROOT / "LICENSE", stage / "LICENSE")
        shutil.copy2(HERE / "第三方组件说明.md", stage / "第三方组件说明.md")
        shutil.copy2(HERE / "requirements.lock", stage / "第三方依赖.lock")
        if not NOTICES.is_dir():
            raise FileNotFoundError("Missing third-party notices directory: " + str(NOTICES))
        # Keep notices under runtime/ so the existing uninstall script's
        # manifest allow-list (app/runtime/tools) also covers them.
        shutil.copytree(NOTICES, stage / "runtime" / "third-party-notices")
        subprocess.run([str(runtime / "python.exe"), "-c",
                        "import faster_whisper,ctranslate2,av,numpy,onnxruntime,tokenizers; print('CPU runtime OK')"],
                       check=True)
        manifest = []
        for folder in ("app", "runtime", "tools"):
            for path in sorted((stage / folder).rglob("*")):
                if path.is_file():
                    with path.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    manifest.append({"path": path.relative_to(stage).as_posix(), "sha256": digest})
        # Root-level generated program files are also removable program files.
        # The three self-deleting uninstall files (卸载辅助.vbs, uninstall.ps1,
        # uninstall-manifest.json) are deliberately kept out of this manifest.
        for name in ROOT_PROGRAM_FILES:
            path = stage / name
            if not path.is_file():
                raise FileNotFoundError("Missing root program file: " + name)
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            manifest.append({"path": name, "sha256": digest})
        manifest.sort(key=lambda item: item["path"])
        if not any(item["path"].startswith("runtime/third-party-notices/") for item in manifest):
            raise RuntimeError("Third-party notices were not included in the manifest")
        if any(item["path"].endswith("ctranslate2/cudnn64_9.dll") for item in manifest):
            raise RuntimeError("NVIDIA cuDNN binary was not excluded from the manifest")
        if not all(any(item["path"] == name for item in manifest) for name in ROOT_PROGRAM_FILES):
            raise RuntimeError("Root program files were not included in the manifest")
        (stage / "uninstall-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        stage.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, required=True, help="Verified archives and wheels/ directory")
    parser.add_argument("--output", type=Path, required=True, help="New directory, must not exist")
    args = parser.parse_args()
    build(args.cache.resolve(), args.output.resolve())
