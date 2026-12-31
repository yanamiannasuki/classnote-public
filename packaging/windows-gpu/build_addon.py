"""Build the optional GPU runtime addon zip for the CPU portable package (G2).

CPU 主包保持 ~170MB、零 NVIDIA 二进制；有 NVIDIA 显卡的用户按需安装本脚本
产出的 ``Classnote-GPU-v<版本>.zip``（解压到 ``<portable>/runtime/cuda-lib/``）。
脚本只从 ``requirements.gpu.lock`` 列出的 wheel 中取出 ``nvidia/*/bin/*.dll`` 与
许可文本，不安装、不运行任何 NVIDIA 代码，也不把大包提交进 Git。

用法（在能联网、有足够空间的 Windows x64 机器上）::

    python packaging/windows-gpu/build_addon.py --cache D:/classnote-gpu-cache \
        --output D:/out/Classnote-GPU-v0.1.0.zip

产物：
* ``Classnote-GPU-v0.1.0.zip``：DLL + addon-manifest.json + licenses/
* ``Classnote-GPU-v0.1.0.zip.sha256``：随 Release 一起上传的校验文件。
"""
import argparse
import hashlib
import json
import os
import stat
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK = HERE / "requirements.gpu.lock"
ADDON_VERSION = "0.1.0"
REQUIRED_DLLS = ("cublas64_12.dll", "cudnn64_9.dll")
PACKAGE_PREFIXES = {
    "nvidia-cublas-cu12": "nvidia/cublas/bin/",
    "nvidia-cudnn-cu12": "nvidia/cudnn/bin/",
}
DLL_NAMES = {
    "nvidia-cublas-cu12": ("cublas64_12.dll", "cublasLt64_12.dll"),
    "nvidia-cudnn-cu12": None,          # None：取该目录下所有 cudnn*.dll
}
PYPI_JSON = "https://pypi.org/pypi/{name}/{version}/json"


class BuildError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# 锁定依赖
# ---------------------------------------------------------------------------

def parse_lock(path):
    """解析 ``name==version --hash=sha256:<hex>`` 形式的锁文件。"""
    entries = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if "==" not in parts[0]:
            raise BuildError("依赖锁格式不正确：%s" % raw)
        name, version = parts[0].split("==", 1)
        hashes = [p.split("=", 1)[1] for p in parts[1:] if p.startswith("--hash=")]
        digests = [h.split(":", 1)[1].lower() for h in hashes if h.startswith("sha256:")]
        if len(digests) != 1:
            raise BuildError("依赖锁缺少唯一 sha256：%s" % raw)
        entries.append({"name": name, "version": version, "sha256": digests[0]})
    if not entries:
        raise BuildError("依赖锁为空：%s" % path)
    return entries


def wheel_name(entry):
    return "%s-%s-py3-none-win_amd64.whl" % (entry["name"].replace("-", "_"), entry["version"])


def file_sha256(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _download_to(url, target, expected_sha256):
    part = str(target) + ".part"
    digest = hashlib.sha256()
    request = urllib.request.Request(url, headers={"User-Agent": "Classnote-GPU-Addon-Build"})
    with urllib.request.urlopen(request, timeout=120) as response, open(part, "wb") as output:
        while True:
            block = response.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
            output.write(block)
    if digest.hexdigest() != expected_sha256:
        os.remove(part)
        raise BuildError("wheel SHA256 校验失败：%s" % target.name)
    os.replace(part, target)


def fetch_wheels(cache, entries, download=True):
    """返回 {包名: wheel 路径}；wheel 缓存于 ``<cache>/wheels/``。"""
    wheels_dir = Path(cache) / "wheels"
    wheels_dir.mkdir(parents=True, exist_ok=True)
    resolved = {}
    for entry in entries:
        target = wheels_dir / wheel_name(entry)
        if target.is_file():
            if file_sha256(target) != entry["sha256"]:
                raise BuildError("缓存 wheel 校验失败：%s" % target.name)
            resolved[entry["name"]] = target
            continue
        if not download:
            raise BuildError("缺少 wheel 且已指定离线模式：%s" % target.name)
        with urllib.request.urlopen(
                PYPI_JSON.format(name=entry["name"], version=entry["version"]), timeout=60) as resp:
            meta = json.load(resp)
        url = next((item["url"] for item in meta.get("urls", [])
                    if item["filename"] == target.name), None)
        if not url:
            raise BuildError("PyPI 未找到 Windows wheel：%s" % target.name)
        _download_to(url, target, entry["sha256"])
        resolved[entry["name"]] = target
    return resolved


# ---------------------------------------------------------------------------
# 安全解压与组装
# ---------------------------------------------------------------------------

def _safe_members(wheel_path):
    """只返回 wheel 内的普通文件条目；拒绝可疑路径/链接。"""
    with zipfile.ZipFile(wheel_path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if not parts or name.startswith("/") or ".." in parts or ":" in parts[0]:
                raise BuildError("wheel 包含非法路径：%s" % info.filename)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise BuildError("wheel 包含符号链接：%s" % info.filename)
            yield name, info


def _is_license(name):
    base = name.rsplit("/", 1)[-1].upper()
    return base.startswith(("LICENSE", "NOTICE", "EULA", "COPYING"))


def extract_package(wheel_path, package, staging):
    """从单个 wheel 取 DLL 与许可文本；返回 {"dlls": [...], "licenses": [...]}。"""
    prefix = PACKAGE_PREFIXES[package]
    allowed_dlls = DLL_NAMES.get(package)
    produced = {"dlls": [], "licenses": []}
    with zipfile.ZipFile(wheel_path) as archive:
        for name, info in _safe_members(wheel_path):
            lower = name.lower()
            kind = None
            if lower.startswith(prefix) and lower.endswith(".dll"):
                base = name.rsplit("/", 1)[-1]
                if allowed_dlls is None or base.lower() in {x.lower() for x in allowed_dlls}:
                    kind = "dll"
            elif _is_license(name) and (".dist-info/" in lower or "/licenses/" in lower):
                kind = "license"
            if kind is None:
                continue
            if kind == "dll":
                target = Path(staging) / name.rsplit("/", 1)[-1]
            else:
                target = Path(staging) / "licenses" / package / name.rsplit("/", 1)[-1]
            if target.exists():
                raise BuildError("文件重名：%s" % target.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(target, "xb") as output:
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    output.write(block)
            produced[kind + "s"].append(target.relative_to(staging).as_posix())
    if not produced["dlls"]:
        raise BuildError("wheel 中没有找到 DLL：%s" % wheel_path.name)
    return produced


def assemble(wheels, version, output, entries=None):
    """把已验证的 wheel 组装成 Addon zip；返回结果摘要。"""
    entries = entries if entries is not None else parse_lock(LOCK)
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise BuildError("输出文件已存在：%s" % output)
    with tempfile.TemporaryDirectory(prefix="classnote-gpu-addon-") as temp:
        staging = Path(temp) / "addon"
        staging.mkdir()
        licenses = []
        components = []
        for entry in entries:
            package = entry["name"]
            if package not in PACKAGE_PREFIXES:
                continue
            wheel = wheels.get(package)
            if not wheel:
                raise BuildError("缺少 wheel：%s" % package)
            produced = extract_package(wheel, package, staging)
            licenses += produced["licenses"]
            components.append({
                "name": package,
                "version": entry["version"],
                "wheel": Path(wheel).name,
                "sha256": entry["sha256"],
            })
        for dll in REQUIRED_DLLS:
            if not (staging / dll).is_file():
                raise BuildError("缺少必需运行库：%s" % dll)
        files = []
        for path in sorted(staging.rglob("*")):
            if path.is_file():
                files.append({
                    "path": path.relative_to(staging).as_posix(),
                    "sha256": file_sha256(path),
                    "bytes": path.stat().st_size,
                })
        manifest = {
            "name": "Classnote GPU Addon",
            "version": version,
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "requires": {"cuda": "12", "cudnn": "9", "platform": "windows-x86_64"},
            "requiredDlls": list(REQUIRED_DLLS),
            "components": components,
            "licenses": sorted(licenses),
            "notice": ("NVIDIA cuBLAS / cuDNN 以 object code 形式随本 Addon 再分发，"
                       "受 NVIDIA 软件许可协议约束；许可文本见 licenses/ 目录。"),
            "files": files,
        }
        (staging / "addon-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(staging.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(staging).as_posix())
    digest = file_sha256(output)
    sidecar = Path(str(output) + ".sha256")
    sidecar.write_text("%s  %s\n" % (digest, output.name), encoding="utf-8")
    return {"path": str(output), "sha256": digest,
            "bytes": output.stat().st_size, "sidecar": str(sidecar),
            "files": len(files)}


def build(cache, output, version=ADDON_VERSION, download=True):
    entries = parse_lock(LOCK)
    wheels = fetch_wheels(cache, entries, download=download)
    return assemble(wheels, version, output, entries)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build Classnote-GPU-v<version>.zip (G2 addon)")
    parser.add_argument("--cache", type=Path, required=True,
                        help="wheel 缓存目录（其下 wheels/ 存放锁定的 wheel）")
    parser.add_argument("--output", type=Path, default=None,
                        help="输出 zip 路径，默认 packaging/windows-gpu/Classnote-GPU-v<版本>.zip")
    parser.add_argument("--version", default=ADDON_VERSION)
    parser.add_argument("--offline", action="store_true", help="只用缓存 wheel，不联网下载")
    args = parser.parse_args(argv)
    output = args.output or (HERE / ("Classnote-GPU-v%s.zip" % args.version))
    result = build(args.cache, output, args.version, download=not args.offline)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BuildError as exc:
        print("构建失败：%s" % exc, file=sys.stderr)
        sys.exit(1)
