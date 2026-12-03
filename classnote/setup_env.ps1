<#
=====================================================================
 setup_env.ps1 —— classnote 环境搭建（可移植，任意 Windows 机器可用）
=====================================================================
 做的事：
   1. 找到系统 Python（3.10 ~ 3.14）
   2. 建虚拟环境 .venv/
   3. 按 requirements.txt 安装依赖
   4. 部署 cuBLAS/cuDNN 到 ctranslate2 目录（GPU 推理必需；失败不影响 CPU）
   5. 验证 ctranslate2 与 CUDA

 用法（PowerShell 5.1 默认禁止执行 .ps1，所以要带 Bypass）：
   powershell -NoProfile -ExecutionPolicy Bypass -File .\setup_env.ps1

 可选参数：
   -Mirror <url>     pip 镜像源。默认用清华源（国内快）。
                     想用官方源就传 -Mirror ""
   -Python <path>    指定系统 Python 的路径（自动探测失败时用）
   -CpuOnly          跳过 cuBLAS 部署，只装 CPU 能跑的部分

 关于系统 Python 的查找顺序：
   1. -Python 参数
   2. 环境变量 CLASSNOTE_PYTHON
   3. py 启动器（py -3）
   4. PATH 里的 python（会跳过 Microsoft Store 的占位版）
   5. %LOCALAPPDATA%\Programs\Python\Python3xx\python.exe
   6. C:\Python3xx\python.exe

 注意：本文件必须以 UTF-8 with BOM 保存。
       否则 PowerShell 5.1 会按 GBK 解释中文，导致语法错。
=====================================================================
#>
param(
    [string]$Mirror = "https://pypi.tuna.tsinghua.edu.cn/simple",
    [string]$Python = "",
    [switch]$CpuOnly
)

$ErrorActionPreference = 'Continue'

# ---- 项目根 = 本脚本所在目录（不再硬编码任何机器路径）----
$Root   = $PSScriptRoot
$Venv   = Join-Path $Root ".venv"
$VenvPy = Join-Path $Venv "Scripts\python.exe"
$LogDir = Join-Path $Root "logs"
$Log    = Join-Path $LogDir "setup.log"
$Req    = Join-Path $Root "requirements.txt"

New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
$env:PYTHONIOENCODING = "utf-8"

function Say($m) {
    $line = "[{0}] {1}" -f (Get-Date -Format "HH:mm:ss"), $m
    Write-Host $line
    Add-Content -LiteralPath $Log -Value $line -Encoding utf8
}

function Fail($m) {
    Say "❌ $m"
    exit 1
}

# =====================================================================
# 0. 找系统 Python
# =====================================================================
function Find-SystemPython {
    # 1) 参数显式指定
    if ($Python) {
        if (Test-Path -LiteralPath $Python) { return $Python }
        Fail "指定的 Python 不存在: $Python"
    }
    # 2) 环境变量
    if ($env:CLASSNOTE_PYTHON -and (Test-Path -LiteralPath $env:CLASSNOTE_PYTHON)) {
        return $env:CLASSNOTE_PYTHON
    }
    # 3) py 启动器
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) {
        try {
            $p = & py -3 -c "import sys; print(sys.executable)" 2>$null
            if ($p -and (Test-Path -LiteralPath $p)) { return $p.Trim() }
        } catch { }
    }
    # 4) PATH 里的 python（跳过 Microsoft Store 占位版）
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -and $cmd.Source -notmatch 'WindowsApps') {
        return $cmd.Source
    }
    # 5) 用户级安装目录（版本号倒序，优先新版）
    if ($env:LOCALAPPDATA) {
        $pyProgs = Join-Path $env:LOCALAPPDATA "Programs\Python"
        if (Test-Path -LiteralPath $pyProgs) {
            $dirs = Get-ChildItem -LiteralPath $pyProgs -Directory -ErrorAction SilentlyContinue |
                    Sort-Object Name -Descending
            foreach ($d in $dirs) {
                $c = Join-Path $d.FullName "python.exe"
                if (Test-Path -LiteralPath $c) { return $c }
            }
        }
    }
    # 6) 常见系统级位置
    foreach ($v in @("314", "313", "312", "311", "310")) {
        $c = "C:\Python$v\python.exe"
        if (Test-Path -LiteralPath $c) { return $c }
    }
    return $null
}

Say "=== classnote 环境搭建 ==="
Say "项目根目录: $Root"

$SysPy = Find-SystemPython
if (-not $SysPy) {
    Say ""
    Say "❌ 没找到可用的 Python。"
    Say "   请先安装 Python 3.10 ~ 3.14：https://www.python.org/downloads/"
    Say "   安装时请勾选「Add Python to PATH」。"
    Say "   若已安装但没检测到，用参数指定："
    Say "       powershell -ExecutionPolicy Bypass -File .\setup_env.ps1 -Python C:\Python312\python.exe"
    exit 1
}
Say "系统 Python: $SysPy"

# ---- 版本检查 ----
$verStr = & $SysPy -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
Say "Python 版本: $verStr"
$parts = "$verStr".Split(".")
$major = [int]$parts[0]
$minor = [int]$parts[1]
if ($major -lt 3 -or ($major -eq 3 -and $minor -lt 10)) {
    Fail "Python 版本过低（$verStr）。本项目需要 3.10 及以上。"
}
if ($major -eq 3 -and $minor -gt 14) {
    Say "⚠️  Python $verStr 未经充分测试（本项目实测到 3.14）。若装依赖失败，可换 3.12/3.13。"
}

# =====================================================================
# 1. 建 venv
# =====================================================================
Say ""
Say "步骤 1/4：建立虚拟环境 $Venv"
if (Test-Path -LiteralPath $VenvPy) {
    Say "  venv 已存在，跳过创建"
} else {
    if (Test-Path -LiteralPath $Venv) {
        Say "  发现残留的 .venv，删除重建"
        Remove-Item -LiteralPath $Venv -Recurse -Force -ErrorAction SilentlyContinue
    }
    & $SysPy -m venv $Venv *>> $Log
    Say "  venv 创建 exit=$LASTEXITCODE"
}
if (-not (Test-Path -LiteralPath $VenvPy)) {
    Say "  详细日志见 $Log"
    Fail "venv 建立失败。常见原因：磁盘空间不足、杀毒软件拦截。"
}

# =====================================================================
# 2. 装依赖
# =====================================================================
Say ""
Say "步骤 2/4：安装依赖"
& $VenvPy -m pip install --upgrade pip *>> $Log
if ($Mirror) {
    Say "  使用镜像源: $Mirror"
    & $VenvPy -m pip install -r $Req -i $Mirror *>> $Log
} else {
    Say "  使用官方 PyPI"
    & $VenvPy -m pip install -r $Req *>> $Log
}
$pipExit = $LASTEXITCODE
Say "  pip exit=$pipExit"
if ($pipExit -ne 0) {
    Say "  安装失败。详细日志：$Log"
    Say "  可以试试换镜像源：-Mirror https://pypi.org/simple"
    Fail "依赖安装失败"
}

# =====================================================================
# 3. 部署 cuBLAS / cuDNN（GPU 才能用；失败也允许继续）
# =====================================================================
Say ""
Say "步骤 3/4：部署 cuBLAS / cuDNN 到 ctranslate2 目录"
if ($CpuOnly) {
    Say "  -CpuOnly：跳过（只用 CPU 转写）"
} else {
    $script = Join-Path $Root "src\setup_cuda_dlls.py"
    if (Test-Path -LiteralPath $script) {
        & $VenvPy $script *>> $Log
        $cudaExit = $LASTEXITCODE
        if ($cudaExit -eq 0) {
            Say "  cuBLAS 部署成功"
        } else {
            Say "  ⚠️ cuBLAS 部署未成功（exit=$cudaExit）。"
            Say "     这不会阻止安装完成 —— 只是之后只能 CPU 转写。"
            Say "     想要 GPU 加速，见 requirements.txt 里的三种获取方式。"
        }
    } else {
        Say "  ⚠️ 找不到 src\setup_cuda_dlls.py，跳过"
    }
}

# =====================================================================
# 4. 验证
# =====================================================================
Say ""
Say "步骤 4/4：验证"
$v = & $VenvPy -c "import ctranslate2 as c; print(c.__version__, c.get_cuda_device_count())" 2>&1
Say "  ctranslate2 版本 / CUDA 设备数: $($v -join ' ')"

Say ""
Say "=== 环境搭建完成 ==="
Say "下一步（两个都要做）："
Say "  1. 复制 .env.example 为 .env，填入你自己的 DeepSeek API Key"
Say "  2. 下载模型：.venv\Scripts\python.exe src\download_model.py"
Say "然后再跑一次体检：.venv\Scripts\python.exe src\check_env.py"
Say "详细说明见 docs\DEPLOY.md"
