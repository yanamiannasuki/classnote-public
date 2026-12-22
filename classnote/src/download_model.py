#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
下载 faster-whisper 的 CTranslate2 模型（默认 large-v3）。

设计要点：
  * 走 hf-mirror.com —— huggingface.co 在部分网络环境下无法访问。
  * 支持 HTTP Range 断点续传（镜像返回 206）。中断后重跑只补缺失部分。
  * 每个文件多轮重试，指数退避，适合挂机过夜。
  * 校验最终字节数与官方一致，避免"看似下完其实是坏文件"。

用法:
    python download_model.py                    # 下 large-v3
    python download_model.py --repo Systran/faster-whisper-medium
"""
import argparse
import os
import shutil
import sys
import time
import urllib.error
import urllib.request

HF_ENDPOINT = os.environ.get("HF_ENDPOINT", "https://hf-mirror.com")

# 官方文件大小（字节），用于完整性校验。None = 不校验/未知。
REPO_FILES = {
    "Systran/faster-whisper-large-v3": {
        ".gitattributes": None,
        "README.md": None,
        "config.json": None,
        "model.bin": 3087284237,
        "preprocessor_config.json": None,
        "tokenizer.json": None,
        "vocabulary.json": None,
    },
    "Systran/faster-whisper-medium": {
        ".gitattributes": None,
        "README.md": None,
        "config.json": None,
        "model.bin": None,
        "tokenizer.json": None,
        "vocabulary.txt": None,
    },
}

# faster-whisper 官方模型映射（large-v3-turbo 使用其官方 utils.py 指向的仓库）。
MODEL_REPOS = {
    "tiny": "Systran/faster-whisper-tiny",
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "large-v3": "Systran/faster-whisper-large-v3",
}
MODEL_MIN_BYTES = {
    "tiny": 64 * 1024 * 1024,
    "base": 128 * 1024 * 1024,
    "small": 420 * 1024 * 1024,
    "medium": 1350 * 1024 * 1024,
    "large-v3-turbo": 1450 * 1024 * 1024,
    "large-v3": 2800 * 1024 * 1024,
}
MODEL_FILES = ["config.json", "model.bin", "tokenizer.json",
               "preprocessor_config.json", "vocabulary.json", "vocabulary.txt"]


def download_model_size(model, dest_dir):
    """下载可选 Whisper 预设到 transcribe.py 使用的本地模型目录。"""
    repo = MODEL_REPOS[model]
    project = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    target = dest_dir or os.path.join(project, "models", "faster-whisper-" + model)
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    free = shutil.disk_usage(os.path.dirname(os.path.abspath(target))).free
    existing = sum(os.path.getsize(os.path.join(base, name))
                   for base, _dirs, names in os.walk(target) for name in names
                   if os.path.isfile(os.path.join(base, name)))
    required = max(0, MODEL_MIN_BYTES[model] - existing) + 512 * 1024 * 1024
    if free < required:
        log("not enough free disk space: %.1f GB free; about %.1f GB recommended"
            % (free / 1024 ** 3, required / 1024 ** 3))
        return 3
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        log("huggingface_hub is missing; install requirements.txt first")
        return 2
    log("model    : %s" % model)
    log("repo     : %s" % repo)
    log("endpoint : %s" % HF_ENDPOINT)
    log("dest     : %s" % target)
    try:
        snapshot_download(repo_id=repo, local_dir=target,
                          endpoint=HF_ENDPOINT, allow_patterns=MODEL_FILES)
    except Exception as exc:  # noqa: BLE001
        log("download incomplete (%s); rerun this command to resume" % type(exc).__name__)
        return 1
    # Older Whisper repositories (e.g. tiny) omit the preprocessor file.
    # faster-whisper uses its default feature extractor when it is absent.
    required = MODEL_FILES[:3]
    if model in ("large-v3", "large-v3-turbo"):
        required = required + ["preprocessor_config.json"]
    if not all(os.path.isfile(os.path.join(target, name))
               for name in required):
        log("download incomplete: required model files are missing")
        return 1
    if not any(os.path.isfile(os.path.join(target, name))
               for name in MODEL_FILES[4:]):
        log("download incomplete: vocabulary file is missing")
        return 1
    weight_size = os.path.getsize(os.path.join(target, "model.bin"))
    if weight_size < MODEL_MIN_BYTES[model]:
        log("download incomplete: model.bin is smaller than expected")
        return 1
    log("ALL FILES COMPLETE")
    return 0


def log(msg):
    """只输出 ASCII 安全字符，避免 Windows GBK 控制台编码崩溃。"""
    ts = time.strftime("%H:%M:%S")
    safe = msg.encode("ascii", "replace").decode("ascii")
    print(f"[{ts}] {safe}", flush=True)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def download_one(repo, filename, dest_dir, max_rounds=60):
    """下载单个文件，支持续传与多轮重试。返回 True/False。"""
    url = f"{HF_ENDPOINT}/{repo}/resolve/main/{filename}"
    dest = os.path.join(dest_dir, filename)
    os.makedirs(os.path.dirname(dest), exist_ok=True)

    expected = REPO_FILES.get(repo, {}).get(filename)

    for attempt in range(1, max_rounds + 1):
        have = os.path.getsize(dest) if os.path.exists(dest) else 0

        if expected is not None and have == expected:
            log(f"  OK (already complete) {filename}  {human(have)}")
            return True

        headers = {"User-Agent": "classnote-downloader/1.0"}
        mode = "wb"
        if have > 0:
            headers["Range"] = f"bytes={have}-"
            mode = "ab"

        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=90) as resp:
                code = resp.status
                # 请求了 Range 但服务器回 200 => 不支持续传，必须从头写
                if have > 0 and code == 200:
                    log("  server ignored Range, restarting file from scratch")
                    have = 0
                    mode = "wb"

                total = None
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total = have + int(cl)

                t0 = time.time()
                base = have
                last_report = 0.0
                with open(dest, mode) as fh:
                    while True:
                        chunk = resp.read(1024 * 1024)  # 1MB
                        if not chunk:
                            break
                        fh.write(chunk)
                        have += len(chunk)
                        now = time.time()
                        if now - last_report >= 20:
                            last_report = now
                            spd = (have - base) / max(now - t0, 0.001)
                            if total:
                                pct = have * 100 / total
                                eta = (total - have) / max(spd, 1)
                                log(f"  {filename}: {pct:5.1f}%  "
                                    f"{human(have)}/{human(total)}  "
                                    f"{human(spd)}/s  ETA {eta/60:.1f}min")
                            else:
                                log(f"  {filename}: {human(have)}  {human(spd)}/s")

            final = os.path.getsize(dest)
            if expected is not None and final != expected:
                log(f"  size mismatch after attempt {attempt}: "
                    f"{final} != {expected}; will resume")
                continue
            log(f"  DONE {filename}  {human(final)}")
            return True

        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            wait = min(60, 3 * attempt)
            log(f"  attempt {attempt} failed ({type(e).__name__}: {e}); "
                f"retry in {wait}s")
            time.sleep(wait)

    log(f"  GIVE UP on {filename} after {max_rounds} rounds")
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None,
                    help="旧版自定义仓库（仅 large-v3 / medium 的文件清单可用）")
    ap.add_argument("--model", choices=sorted(MODEL_REPOS),
                    help="下载 tiny / base / small / medium / large-v3-turbo / large-v3")
    ap.add_argument("--out", default=None,
                    help="模型保存目录（默认 <project>/models/<model-name>）")
    args = ap.parse_args()

    if args.model:
        return download_model_size(args.model, args.out)

    here = os.path.dirname(os.path.abspath(__file__))
    project = os.path.dirname(here)
    repo = args.repo or "Systran/faster-whisper-large-v3"
    model_name = repo.split("/")[-1]
    dest_dir = args.out or os.path.join(project, "models", model_name)

    files = list(REPO_FILES.get(repo, {}).keys())
    if not files:
        log(f"unknown repo {args.repo}; pass files explicitly")
        return 2

    log(f"endpoint : {HF_ENDPOINT}")
    log(f"repo     : {repo}")
    log(f"dest     : {dest_dir}")
    log(f"files    : {len(files)}")

    all_ok = True
    for fn in files:
        if not download_one(repo, fn, dest_dir):
            all_ok = False
            break  # model.bin 优先且最关键，失败就停

    if all_ok:
        log("ALL FILES COMPLETE")
        return 0
    log("INCOMPLETE - rerun this script to resume")
    return 1


if __name__ == "__main__":
    sys.exit(main())
