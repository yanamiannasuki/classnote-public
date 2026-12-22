import argparse
import json
import math
import os
from pathlib import Path
import re
import runpy
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.request
import wave

parser = argparse.ArgumentParser()
parser.add_argument("--package", type=Path, required=True)
parser.add_argument("--skip-model", action="store_true")
args = parser.parse_args()
root = args.package.resolve()
data = root / "userdata"
if data.exists():
    raise SystemExit("Refusing to test a package with existing userdata")
runpy.run_path(str(root / "bootstrap.py"))["initialize"]()
python = root / "runtime/python/python.exe"
env = os.environ.copy()
for key in ("PYTHONPATH", "PYTHONHOME", "CUDA_PATH"):
    env.pop(key, None)
env.update(CLASSNOTE_CODE_ROOT=str(root / "app/classnote"), CLASSNOTE_DATA_ROOT=str(data),
           FFMPEG_DIR=str(root / "tools/ffmpeg"), PYTHONUTF8="1",
           PYTHONDONTWRITEBYTECODE="1",
           PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
base = "http://127.0.0.1:" + str(port)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
token = ""


def request(path, payload=None, binary=False):
    headers = {}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json", "X-Classnote-Token": token}
    with opener.open(urllib.request.Request(base + path, data=body, headers=headers), timeout=30) as res:
        result = res.read()
    return result if binary else json.loads(result)


def wait_for(fn, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            result = fn()
            if result:
                return result
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(2)
    raise TimeoutError("Timed out: " + fn.__name__)


log = (data / "logs/smoke-server.log").open("wb")
proc = subprocess.Popen([str(python), str(root / "app/classnote-webui/server.py"),
                         "--root", str(data), "--port", str(port)],
                        env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW)
try:
    def page():
        return request("/", binary=True).decode("utf8")
    html = wait_for(page, 60)
    token = re.search(r'window\.__CN_TOKEN__="([^"]+)"', html).group(1)
    runtime = request("/api/runtime")
    assert runtime["portable"] and runtime["configuredDevice"] == "cpu", runtime
    assert request("/api/courses")["courses"] == []
    subprocess.run([str(root / "tools/ffmpeg/ffmpeg.exe"), "-version"],
                   stdout=subprocess.DEVNULL, check=True)
    request("/api/portable/export", {}, binary=True)
    print("PASS: bundled runtime, ffmpeg, UI, CPU settings, export", flush=True)
    if not args.skip_model:
        tiny = next(m for m in runtime["models"] if m["id"] == "tiny")
        if not tiny["downloaded"]:
            request("/api/models/download", {"model": "tiny"})
        def downloaded():
            if any(m["id"] == "tiny" and m["downloaded"] for m in request("/api/runtime")["models"]):
                return True
            task = next((x for x in request("/api/models/downloads")["downloads"]
                         if x["model"] == "tiny"), None)
            if task and task["state"] == "failed":
                raise RuntimeError("Model download failed")
            return task and task["state"] == "done"
        wait_for(downloaded, 600)
        print("PASS: tiny model download", flush=True)
        audio = data / ".cache" / "smoke-audio.wav"
        # Use the Windows speech synthesizer when available. A generated tone
        # still exercises decoding and inference on systems without a voice.
        speech = """
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SetOutputToWaveFile($env:CN_SMOKE_WAV)
$s.Speak('This is a classroom recording for testing the notes application. Today we review the main points of the lesson.')
$s.Dispose()
"""
        import base64
        ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        speech_env = os.environ.copy()
        speech_env["CN_SMOKE_WAV"] = str(audio)
        try:
            subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-EncodedCommand",
                            base64.b64encode(speech.encode("utf-16le")).decode("ascii")],
                           env=speech_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError):
            pass
        if not audio.exists() or audio.stat().st_size < 100:
            with wave.open(str(audio), "wb") as out:
                out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                out.writeframes(b"".join(struct.pack("<h", int(5000 * math.sin(i * 0.17)))
                                         for i in range(32000)))
        job = request("/api/standalone", {"path": str(audio), "language": "en",
                                          "model": "tiny", "aiSummary": False})["id"]
        def finished():
            status = request("/api/jobs/" + job)
            if status["state"] in ("failed", "cancelled", "interrupted"):
                raise RuntimeError("Transcription failed: " + str(status.get("error")))
            return status["state"] == "done"
        wait_for(finished, 600)
        print("PASS: CPU INT8 standalone transcription", flush=True)
    request("/api/portable/stop", {})
    proc.wait(timeout=20)
    print("PASS: clean stop", flush=True)
finally:
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=20)
    log.close()
