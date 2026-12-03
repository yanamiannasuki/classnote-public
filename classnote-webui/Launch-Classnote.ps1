$ErrorActionPreference = 'Stop'
$webui = $PSScriptRoot
$root = [IO.Path]::GetFullPath((Join-Path $webui '..\classnote'))
$python = Join-Path $root '.venv\Scripts\python.exe'
$server = Join-Path $webui 'server.py'
$url = 'http://127.0.0.1:8799'
$logs = Join-Path $root 'logs'
$stdout = Join-Path $logs 'webui-launcher.out.log'
$stderr = Join-Path $logs 'webui-launcher.err.log'

function Test-ClassnoteServer {
    try {
        $response = Invoke-WebRequest -Uri "$url/api/courses" -TimeoutSec 2 -UseBasicParsing
        return ($response.StatusCode -eq 200 -and $response.Content.Contains('"courses"'))
    } catch {
        return $false
    }
}

if (-not (Test-Path -LiteralPath $python)) {
    $ws = New-Object -ComObject WScript.Shell
    [void]$ws.Popup('classnote Python 环境不存在。请先在 classnote 文件夹运行 setup_env.ps1。', 0, 'classnote 尚未准备好', 48)
    exit 1
}
if (-not (Test-Path -LiteralPath $server)) {
    $ws = New-Object -ComObject WScript.Shell
    [void]$ws.Popup("找不到本地 Web UI 服务文件：`n$server", 0, 'classnote 启动失败', 16)
    exit 1
}

if (-not (Test-ClassnoteServer)) {
    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $env:PYTHONIOENCODING = 'utf-8'
    Start-Process -FilePath $python `
        -ArgumentList @($server, '--root', $root, '--port', '8799') `
        -WorkingDirectory $webui -WindowStyle Hidden `
        -RedirectStandardOutput $stdout -RedirectStandardError $stderr | Out-Null

    $ready = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-ClassnoteServer) { $ready = $true; break }
    }
} else {
    $ready = $true
}

if ($ready) {
    Start-Process $url
} else {
    $ws = New-Object -ComObject WScript.Shell
    [void]$ws.Popup("classnote 服务未能在 20 秒内启动。`n日志：`n$stdout`n$stderr", 0, 'classnote 启动失败', 48)
    exit 1
}