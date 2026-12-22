param([switch]$AuditOnly)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework
$root = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')
$manifestPath = Join-Path $root 'uninstall-manifest.json'
function Show-Message($text, $icon = 'Information') {
    [void][System.Windows.MessageBox]::Show($text, 'Classnote 卸载辅助', 'OK', $icon)
}
try {
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw '缺少程序清单，未执行卸载。' }
    $python = Join-Path $root 'runtime\python\python.exe'
    $running = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath -eq $python }
    if ($running) { throw 'Classnote 仍在运行。请先在网页的便携版工具中停止服务。' }
    $entries = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $approved = New-Object 'System.Collections.Generic.List[string]'
    $hashes = @{}
    $skipped = 0
    foreach ($entry in $entries) {
        $rel = [string]$entry.path
        if ($rel -notmatch '^(app|runtime|tools)/' -or $rel -match '(^|/)\.\.?(/|$)|[:\\]') {
            throw '程序清单含有无效路径，未执行卸载。'
        }
        if (($rel.Split('/') | Where-Object { -not $_ -or $_ -match '[. ]$' }) -or $hashes.ContainsKey($rel)) {
            throw '程序清单包含无效或重复路径。'
        }
        $hashes[$rel] = [string]$entry.sha256
        $path = [IO.Path]::GetFullPath((Join-Path $root $rel))
        if (-not $path.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) { throw '路径越界。' }
        $current = $root
        $linked = $false
        foreach ($part in $rel.Split('/')) {
            $current = Join-Path $current $part
            if (Test-Path -LiteralPath $current) {
                $item = Get-Item -LiteralPath $current -Force
                if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { $linked = $true; break }
            }
        }
        if ($linked -or -not (Test-Path -LiteralPath $path -PathType Leaf)) { $skipped++; continue }
        if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $entry.sha256) { $skipped++; continue }
        $approved.Add($path)
    }
    if ($AuditOnly) { Write-Output "Verified=$($approved.Count) Skipped=$skipped"; exit 0 }
    $answer = [System.Windows.MessageBox]::Show(
        "将删除清单中 $($approved.Count) 个未修改的程序文件。userdata 和修改过的文件会保留。继续？",
        'Classnote 卸载辅助', 'YesNo', 'Warning', 'No')
    if ($answer -ne 'Yes') { exit 0 }
    foreach ($path in $approved) {
        # Recheck the file immediately before removing it.
        $current = $root
        $linked = $false
        foreach ($part in $path.Substring($root.Length + 1).Split('\')) {
            $current = Join-Path $current $part
            if ((Get-Item -LiteralPath $current -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                $linked = $true; break
            }
        }
        if ($linked) { $skipped++; continue }
        $relative = $path.Substring($root.Length + 1).Replace('\','/')
        if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $hashes[$relative]) { $skipped++; continue }
        Remove-Item -LiteralPath $path -Force
    }
    $desktop = [Environment]::GetFolderPath('Desktop')
    $link = Join-Path $desktop 'Classnote CPU.lnk'
    if (Test-Path -LiteralPath $link -PathType Leaf) {
        $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
        if ($shortcut.TargetPath -eq (Join-Path $root '启动 Classnote.vbs')) {
            Remove-Item -LiteralPath $link
        }
    }
    Show-Message "程序文件已处理，跳过 $skipped 个文件。userdata 未删除。请检查并自行保留或删除剩余目录。"
} catch {
    if ($AuditOnly) { throw }
    Show-Message ("卸载未完成：" + $_.Exception.Message) 'Error'
    exit 1
}
