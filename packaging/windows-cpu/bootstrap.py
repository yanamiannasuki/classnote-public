"""Initialize a portable user directory and launch without a console window."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "userdata"
APP = ROOT / "app"
PYTHON = ROOT / "runtime" / "python" / "python.exe"
LAUNCHER = ROOT / "启动 Classnote.vbs"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DEFAULTS = """defaults:
  whisper_model: small
  compute_type: int8
  device: cpu
  language: zh
  summary_model: deepseek-flash
  output: md

courses:
"""


def message(text, title="Classnote", flags=0x40):
    return ctypes.windll.user32.MessageBoxW(None, text, title, flags)


def safe_directory(path):
    """Refuse junctions/symlinks anywhere below the portable root."""
    relative = path.relative_to(ROOT)
    current = ROOT
    for part in relative.parts:
        current = current / part
        if current.exists() and getattr(current.lstat(), "st_file_attributes", 0) & 0x400:
            raise RuntimeError("数据目录包含链接或目录联接：" + str(current))
        current.mkdir(exist_ok=True)
    return path


def write_new(path, content):
    try:
        with path.open("xb") as out:
            out.write(content)
    except FileExistsError:
        pass


def initialize():
    for path in (DATA, DATA / "data", DATA / "audio", DATA / "transcripts",
                 DATA / "models", DATA / "logs", DATA / ".cache",
                 DATA / "prompts", DATA / "prompts" / "courses"):
        safe_directory(path)
    write_new(DATA / ".classnote-portable-root", b"1\n")
    write_new(DATA / "courses.yaml", DEFAULTS.encode("utf-8"))
    for rel in (Path("base.md"), Path("courses") / "_template.md"):
        write_new(DATA / "prompts" / rel, (APP / "classnote" / "prompts" / rel).read_bytes())


def create_shortcut():
    # Paths are passed through environment variables, never interpolated into PowerShell.
    script = r"""
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$link = Join-Path $desktop 'Classnote CPU.lnk'
if (Test-Path -LiteralPath $link) {
    $existing = $shell.CreateShortcut($link)
    if ($existing.TargetPath -and $existing.TargetPath -ne $env:CN_LAUNCHER) {
        throw '桌面已有同名快捷方式，未覆盖。'
    }
}
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = $env:CN_LAUNCHER
$shortcut.WorkingDirectory = $env:CN_ROOT
$shortcut.IconLocation = $env:CN_ICON
$shortcut.Save()
"""
    import base64
    env = os.environ.copy()
    env.update(CN_LAUNCHER=str(LAUNCHER), CN_ROOT=str(ROOT),
               CN_ICON=str(APP / "classnote-webui" / "icon.ico"))
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    subprocess.run(["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                    "-EncodedCommand", encoded], env=env, creationflags=NO_WINDOW,
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def launch():
    initialize()
    choice = DATA / ".shortcut-choice"
    if not choice.exists():
        answer = message("是否在桌面创建 Classnote CPU 快捷方式？\n建议创建，之后也可以手动创建。",
                         "首次启动", 0x24)
        if answer == 6:
            try:
                create_shortcut()
            except subprocess.CalledProcessError:
                message("快捷方式创建失败。可运行“创建桌面快捷方式.vbs”重试。", flags=0x30)
        write_new(choice, b"asked\n")
    env = os.environ.copy()
    env.update(CLASSNOTE_CODE_ROOT=str(APP / "classnote"),
               CLASSNOTE_DATA_ROOT=str(DATA),
               FFMPEG_DIR=str(ROOT / "tools" / "ffmpeg"),
               PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1")
    server = APP / "classnote-webui" / "server.py"
    with (DATA / "logs" / "launcher.log").open("ab") as log:
        proc = subprocess.Popen([str(PYTHON), str(server), "--root", str(DATA),
                                 "--port", "18765", "--open"], cwd=str(APP),
                                env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=log, creationflags=NO_WINDOW)
    # Surface immediate startup errors. The server remains running after this exits.
    time.sleep(2)
    if proc.poll() not in (None, 0):
        raise RuntimeError("服务启动失败，请查看 userdata\\logs\\launcher.log")


if __name__ == "__main__":
    try:
        if "--shortcut" in sys.argv[1:]:
            create_shortcut()
            message("桌面快捷方式已创建。")
        else:
            launch()
    except Exception as exc:
        message("启动失败：\n" + str(exc), flags=0x10)
        sys.exit(1)
