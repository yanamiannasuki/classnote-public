param(
    [switch]$AuditOnly,
    [switch]$Execute,
    [switch]$KeepSelf
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase
Add-Type -AssemblyName System.Windows.Forms

$root = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')
$manifestPath = Join-Path $root 'uninstall-manifest.json'
$rootProgramFiles = @(
    'bootstrap.py',
    '启动 Classnote.vbs',
    '创建桌面快捷方式.vbs',
    'LICENSE',
    '使用说明.md',
    '第三方组件说明.md',
    '第三方依赖.lock'
)

function Show-Message($text, $icon = 'Information') {
    [void][System.Windows.MessageBox]::Show($text, 'Classnote 卸载辅助', 'OK', $icon)
}

function Test-IsReparsePoint([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    $item = Get-Item -LiteralPath $Path -Force
    return [bool]($item.Attributes -band [IO.FileAttributes]::ReparsePoint)
}

function Test-ReparseInPath([string]$Root, [string]$RelativePath) {
    $current = $Root
    foreach ($part in ($RelativePath -split '/')) {
        if ([string]::IsNullOrEmpty($part)) { return $true }
        $current = Join-Path $current $part
        if (Test-IsReparsePoint $current) { return $true }
    }
    return $false
}

function Get-RelativePath([string]$Root, [string]$FullPath) {
    return $FullPath.Substring($Root.Length + 1).Replace('\', '/')
}

function Get-FileSha256([string]$Path) {
    # Use .NET directly: Get-FileHash can disappear when this script is launched
    # from an environment whose PSModulePath was inherited from PowerShell 7.
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try {
            $hash = $sha.ComputeHash($stream)
        } finally {
            $stream.Dispose()
        }
        return ([System.BitConverter]::ToString($hash)).Replace('-', '')
    } finally {
        $sha.Dispose()
    }
}

function Start-SelfDelete {
    param([string]$Root, [hashtable]$ExpectedHashes)
    $targets = New-Object 'System.Collections.Generic.List[string]'
    foreach ($name in @('卸载辅助.vbs', 'uninstall.ps1', 'uninstall-manifest.json')) {
        if (-not $ExpectedHashes.ContainsKey($name)) { continue }
        $path = Join-Path $Root $name
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
        if (Test-IsReparsePoint $path) { continue }
        if ((Get-FileSha256 $path) -ne $ExpectedHashes[$name]) { continue }
        $targets.Add($path)
    }
    if ($targets.Count -eq 0) { return }
    $commands = @()
    foreach ($target in $targets) {
        $commands += ('del /f /q "' + $target + '"')
    }
    $command = 'ping -n 3 127.0.0.1 >nul & ' + ($commands -join ' & ')
    Start-Process -FilePath $env:ComSpec -ArgumentList ('/d /c ' + $command) -WindowStyle Hidden
}

function Invoke-UninstallWork {
    param(
        [string]$Root,
        [string[]]$Approved,
        [hashtable]$Hashes,
        [scriptblock]$Progress
    )
    $filesDeleted = 0
    $bytecodeDeleted = 0
    $dirsDeleted = 0
    $skipped = 0
    $shortcutRemoved = $false
    $errors = New-Object 'System.Collections.Generic.List[string]'
    $state = @{
        Stage = '校验清单'; Percent = 0; Files = 0; Bytecode = 0
        Dirs = 0; Skipped = 0; Total = $Approved.Count
    }
    & $Progress $state.Clone()

    # 1. Delete manifest-verified program files. Re-check path and hash right before each delete.
    $state.Stage = '删除程序文件'
    & $Progress $state.Clone()
    for ($i = 0; $i -lt $Approved.Count; $i++) {
        $path = $Approved[$i]
        try {
            $rel = Get-RelativePath $Root $path
            $ok = $true
            if (Test-ReparseInPath $Root $rel) { $ok = $false }
            if ($ok -and -not (Test-Path -LiteralPath $path -PathType Leaf)) { $ok = $false }
            if ($ok -and (Test-IsReparsePoint $path)) { $ok = $false }
            if ($ok -and ((Get-FileSha256 $path) -ne $Hashes[$rel])) { $ok = $false }
            if ($ok) {
                Remove-Item -LiteralPath $path -Force
                $filesDeleted++
            } else {
                $skipped++
            }
        } catch {
            $errors.Add($_.Exception.Message)
        }
        if ((($i + 1) % 25 -eq 0) -or ($i + 1 -eq $Approved.Count)) {
            if ($Approved.Count -gt 0) {
                $state.Percent = [Math]::Floor(($i + 1) * 70 / $Approved.Count)
            } else {
                $state.Percent = 70
            }
            $state.Files = $filesDeleted + $bytecodeDeleted
            $state.Bytecode = $bytecodeDeleted
            $state.Dirs = $dirsDeleted
            $state.Skipped = $skipped
            & $Progress $state.Clone()
        }
    }
    $state.Percent = 70
    & $Progress $state.Clone()

    # 2. Remove only Python bytecode caches (__pycache__/*.pyc and *.pyo) under app/runtime/tools.
    #    Never touch userdata/, files that were in the manifest (modified ones stay), or reparse points.
    $state.Stage = '清理字节码缓存'
    & $Progress $state.Clone()
    foreach ($base in @('app', 'runtime', 'tools')) {
        $basePath = Join-Path $Root $base
        if (-not (Test-Path -LiteralPath $basePath -PathType Container)) { continue }
        if (Test-IsReparsePoint $basePath) { continue }
        $stack = New-Object System.Collections.Stack
        $stack.Push($basePath)
        while ($stack.Count -gt 0) {
            $dir = [string]$stack.Pop()
            if (Test-IsReparsePoint $dir) { continue }
            $isPycache = ((Split-Path -Leaf $dir) -eq '__pycache__')
            foreach ($child in @(Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue)) {
                if ($child.PSIsContainer) {
                    if (-not ($child.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                        $stack.Push($child.FullName)
                    }
                    continue
                }
                if (-not $isPycache) { continue }
                $ext = $child.Extension.ToLowerInvariant()
                if ($ext -ne '.pyc' -and $ext -ne '.pyo') { continue }
                try {
                    if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
                    $rel = Get-RelativePath $Root $child.FullName
                    if ($Hashes.ContainsKey($rel)) { continue }
                    if (Test-ReparseInPath $Root $rel) { continue }
                    Remove-Item -LiteralPath $child.FullName -Force
                    $bytecodeDeleted++
                } catch {
                    $errors.Add($_.Exception.Message)
                }
            }
        }
    }
    $filesDeleted += 0
    $state.Percent = 85
    $state.Files = $filesDeleted + $bytecodeDeleted
    $state.Bytecode = $bytecodeDeleted
    & $Progress $state.Clone()

    # 3. Remove empty directories bottom-up under app/runtime/tools only.
    $state.Stage = '清理空目录'
    & $Progress $state.Clone()
    foreach ($base in @('app', 'runtime', 'tools')) {
        $basePath = Join-Path $Root $base
        if (-not (Test-Path -LiteralPath $basePath -PathType Container)) { continue }
        if (Test-IsReparsePoint $basePath) { continue }
        $dirs = New-Object 'System.Collections.Generic.List[string]'
        $stack = New-Object System.Collections.Stack
        $stack.Push($basePath)
        while ($stack.Count -gt 0) {
            $dir = [string]$stack.Pop()
            if (Test-IsReparsePoint $dir) { continue }
            $dirs.Add($dir)
            foreach ($child in @(Get-ChildItem -LiteralPath $dir -Directory -Force -ErrorAction SilentlyContinue)) {
                if (-not ($child.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                    $stack.Push($child.FullName)
                }
            }
        }
        $sorted = @($dirs | Sort-Object { $_.Length } -Descending)
        foreach ($dir in $sorted) {
            if (-not (Test-Path -LiteralPath $dir -PathType Container)) { continue }
            if (Test-IsReparsePoint $dir) { continue }
            $rel = Get-RelativePath $Root $dir
            if (Test-ReparseInPath $Root $rel) { continue }
            $remaining = @(Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue)
            if ($remaining.Count -eq 0) {
                try {
                    Remove-Item -LiteralPath $dir -Force
                    $dirsDeleted++
                } catch {
                    $errors.Add($_.Exception.Message)
                }
            }
        }
    }
    $state.Percent = 95
    $state.Dirs = $dirsDeleted
    & $Progress $state.Clone()

    # 4. Remove the desktop shortcut only if it still points to this package's launcher.
    $state.Stage = '清理桌面快捷方式'
    & $Progress $state.Clone()
    try {
        $desktop = [Environment]::GetFolderPath('Desktop')
        $link = Join-Path $desktop 'Classnote CPU.lnk'
        if (Test-Path -LiteralPath $link -PathType Leaf) {
            if (-not (Test-IsReparsePoint $link)) {
                $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
                if ($shortcut.TargetPath -eq (Join-Path $Root '启动 Classnote.vbs')) {
                    Remove-Item -LiteralPath $link -Force
                    $shortcutRemoved = $true
                }
            }
        }
    } catch {
        $errors.Add($_.Exception.Message)
    }

    $state.Stage = '完成'
    $state.Percent = 100
    $state.Files = $filesDeleted + $bytecodeDeleted
    $state.Bytecode = $bytecodeDeleted
    $state.Dirs = $dirsDeleted
    $state.Skipped = $skipped
    & $Progress $state.Clone()

    return [pscustomobject]@{
        FilesDeleted = $filesDeleted
        BytecodeDeleted = $bytecodeDeleted
        DirsDeleted = $dirsDeleted
        Skipped = $skipped
        ShortcutRemoved = $shortcutRemoved
        Errors = $errors
        Success = ($errors.Count -eq 0)
    }
}

$selfHashes = @{}
foreach ($name in @('卸载辅助.vbs', 'uninstall.ps1', 'uninstall-manifest.json')) {
    $selfPath = Join-Path $root $name
    if ((Test-Path -LiteralPath $selfPath -PathType Leaf) -and -not (Test-IsReparsePoint $selfPath)) {
        $selfHashes[$name] = Get-FileSha256 $selfPath
    }
}

try {
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw '缺少程序清单，未执行卸载。' }
    $python = Join-Path $root 'runtime\python\python.exe'
    $running = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath -eq $python }
    if ($running) { throw 'Classnote 仍在运行。请先在网页的便携版工具中停止服务。' }

    # Do not wrap in @(): Windows PowerShell 5.1 emits the top-level JSON array as
    # one pipeline object, and @() would nest it into a single element.
    $entries = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $approved = New-Object 'System.Collections.Generic.List[string]'
    $hashes = @{}
    $skipped = 0
    foreach ($entry in $entries) {
        $rel = [string]$entry.path
        if ($rel -notmatch '^(app|runtime|tools)/' -and ($rootProgramFiles -notcontains $rel)) {
            throw '程序清单含有无效路径，未执行卸载。'
        }
        if ($rel -match '(^|/)\.\.?(/|$)|[:\\]') {
            throw '程序清单含有无效路径，未执行卸载。'
        }
        if (($rel.Split('/') | Where-Object { -not $_ -or $_ -match '[. ]$' }) -or $hashes.ContainsKey($rel)) {
            throw '程序清单包含无效或重复路径。'
        }
        $sha = [string]$entry.sha256
        if ($sha -notmatch '^[0-9a-fA-F]{64}$') {
            throw '程序清单含有无效哈希，未执行卸载。'
        }
        $hashes[$rel] = $sha
        $path = [IO.Path]::GetFullPath((Join-Path $root $rel))
        if (-not $path.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) { throw '路径越界。' }
        if (Test-ReparseInPath $root $rel) { $skipped++; continue }
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { $skipped++; continue }
        if ((Get-FileSha256 $path) -ne $sha) { $skipped++; continue }
        $approved.Add($path)
    }
    if ($AuditOnly) {
        Write-Output "Verified=$($approved.Count) Skipped=$skipped"
        exit 0
    }
    if ($Execute) {
        $noop = { param($state) }
        $result = Invoke-UninstallWork -Root $root -Approved ([string[]]$approved) -Hashes $hashes -Progress $noop
        Write-Output ("DeletedFiles=$($result.FilesDeleted) Bytecode=$($result.BytecodeDeleted) Dirs=$($result.DirsDeleted) Skipped=$($result.Skipped) Shortcut=$($result.ShortcutRemoved) Errors=$($result.Errors.Count)")
        foreach ($err in $result.Errors) { Write-Output ("ERROR: " + $err) }
        if ($result.Success -and -not $KeepSelf) {
            Start-SelfDelete -Root $root -ExpectedHashes $selfHashes
        }
        if ($result.Success) { exit 0 } else { exit 1 }
    }
} catch {
    if ($AuditOnly -or $Execute) { throw }
    Show-Message ("卸载未完成：" + $_.Exception.Message) 'Error'
    exit 1
}

$xaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="Classnote 卸载辅助" Width="680" Height="500"
        WindowStartupLocation="CenterScreen" ResizeMode="NoResize" Background="#FAFAF7">
  <Grid Margin="22">
    <Grid.RowDefinitions>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="*"/>
      <RowDefinition Height="Auto"/>
    </Grid.RowDefinitions>
    <TextBlock Grid.Row="0" Text="Classnote 卸载辅助" FontSize="20" FontWeight="SemiBold" Margin="0,0,0,12"/>
    <Grid Grid.Row="1">
      <StackPanel x:Name="ConfirmPanel">
        <TextBlock x:Name="ConfirmSummary" TextWrapping="Wrap" FontSize="13" Margin="0,0,0,10"/>
        <Border Background="#FDECEC" BorderBrush="#B42318" BorderThickness="1" Padding="10" Margin="0,0,0,10">
          <TextBlock TextWrapping="Wrap" Foreground="#7F1D1D" FontWeight="SemiBold"
                     Text="卸载前请先在网页「便携版工具 → 导出用户数据」自助备份。"/>
        </Border>
        <TextBlock TextWrapping="Wrap" FontSize="13" Foreground="#555555"
                   Text="将只删除清单中哈希未变化的程序文件；userdata/、被修改过的文件、用户额外放入的文件都会保留。"/>
        <TextBlock TextWrapping="Wrap" FontSize="12" Foreground="#888888" Margin="0,10,0,0"
                   Text="完成卸载并关闭窗口后，会清理程序文件、空目录、字节码缓存和本卸载辅助自身。"/>
      </StackPanel>
      <StackPanel x:Name="ExecutePanel" Visibility="Collapsed">
        <TextBlock x:Name="StageText" FontSize="14" FontWeight="SemiBold" Margin="0,0,0,10"/>
        <ProgressBar x:Name="ProgressBar" Height="18" Minimum="0" Maximum="100" Value="0" Margin="0,0,0,10"/>
        <TextBlock x:Name="CountText" TextWrapping="Wrap" FontSize="13" Foreground="#555555"/>
        <TextBlock Text="正在执行卸载，请勿关闭窗口或启动 Classnote。" FontSize="12" Foreground="#888888" Margin="0,10,0,0"/>
      </StackPanel>
      <StackPanel x:Name="CompletePanel" Visibility="Collapsed">
        <TextBlock x:Name="ResultText" TextWrapping="Wrap" FontSize="13"/>
      </StackPanel>
    </Grid>
    <StackPanel Grid.Row="2" Orientation="Horizontal" HorizontalAlignment="Right" Margin="0,16,0,0">
      <Button x:Name="StartButton" Content="开始卸载" Width="110" Height="32" Margin="0,0,8,0" IsDefault="True"/>
      <Button x:Name="CancelButton" Content="取消" Width="90" Height="32"/>
      <Button x:Name="CloseButton" Content="关闭" Width="90" Height="32" Visibility="Collapsed"/>
    </StackPanel>
  </Grid>
</Window>
'@

try {
    $window = [System.Windows.Markup.XamlReader]::Parse($xaml)
} catch {
    Show-Message ("无法创建卸载窗口：" + $_.Exception.Message) 'Error'
    exit 1
}
$script:UninstallWindow = $window
$script:UninstallRoot = $root
$script:UninstallApproved = [string[]]$approved
$script:UninstallHashes = $hashes
$script:UninstallRunning = $false
$script:UninstallResult = $null

$confirmPanel = $window.FindName('ConfirmPanel')
$executePanel = $window.FindName('ExecutePanel')
$completePanel = $window.FindName('CompletePanel')
$confirmSummary = $window.FindName('ConfirmSummary')
$startButton = $window.FindName('StartButton')
$cancelButton = $window.FindName('CancelButton')
$closeButton = $window.FindName('CloseButton')
$stageText = $window.FindName('StageText')
$progressBar = $window.FindName('ProgressBar')
$countText = $window.FindName('CountText')
$resultText = $window.FindName('ResultText')

$script:UIConfirmPanel = $confirmPanel
$script:UIExecutePanel = $executePanel
$script:UICompletePanel = $completePanel
$script:UIStartButton = $startButton
$script:UICancelButton = $cancelButton
$script:UICloseButton = $closeButton
$script:UIStageText = $stageText
$script:UIProgressBar = $progressBar
$script:UICountText = $countText
$script:UIResultText = $resultText

$confirmSummary.Text = "清单校验通过：将删除 $($approved.Count) 个未修改的程序文件。userdata/ 和修改过/无关文件会保留。"
if ($skipped -gt 0) {
    $confirmSummary.Text += " 另有 $skipped 个清单文件不存在或已被修改，将保留。"
}

$window.Add_Closing({
    param($sender, $e)
    if ($script:UninstallRunning) { $e.Cancel = $true }
})
$startButton.Add_Click({
    $script:UninstallRunning = $true
    $script:UIConfirmPanel.Visibility = 'Collapsed'
    $script:UIExecutePanel.Visibility = 'Visible'
    $script:UIStartButton.Visibility = 'Collapsed'
    $script:UICancelButton.Visibility = 'Collapsed'
    $script:UIStageText.Text = '准备中…'
    $script:UIProgressBar.Value = 0
    $sink = {
        param($state)
        $script:UIStageText.Text = [string]$state.Stage
        $script:UIProgressBar.Value = [double]$state.Percent
        $script:UICountText.Text = "已删除文件：$($state.Files)（含字节码 $($state.Bytecode)）；已清理空目录：$($state.Dirs)；跳过：$($state.Skipped)"
        $script:UninstallWindow.Dispatcher.Invoke([System.Windows.Threading.DispatcherPriority]::Background, [Action]{})
        [System.Windows.Forms.Application]::DoEvents()
    }.GetNewClosure()
    try {
        $result = Invoke-UninstallWork -Root $script:UninstallRoot -Approved $script:UninstallApproved -Hashes $script:UninstallHashes -Progress $sink
    } catch {
        $script:UninstallRunning = $false
        $script:UIExecutePanel.Visibility = 'Collapsed'
        $script:UICompletePanel.Visibility = 'Visible'
        $script:UIResultText.Text = "卸载未完成：" + $_.Exception.Message
        $script:UICloseButton.Visibility = 'Visible'
        return
    }
    $script:UninstallResult = $result
    $script:UninstallRunning = $false
    $script:UIExecutePanel.Visibility = 'Collapsed'
    $script:UICompletePanel.Visibility = 'Visible'
    $shortcutText = if ($result.ShortcutRemoved) { '已清理' } else { '未找到或不属于本包，未处理' }
    $summary = "卸载完成。`n`n已删除程序文件：$($result.FilesDeleted)`n其中字节码缓存：$($result.BytecodeDeleted)`n已清理空目录：$($result.DirsDeleted)`n跳过/保留清单文件：$($result.Skipped)`n桌面快捷方式：$shortcutText`n`nuserdata/ 未删除。"
    if ($result.Errors.Count -gt 0) {
        $summary += "`n`n以下项目处理失败（已保留）：`n" + ($result.Errors -join "`n")
    }
    $script:UIResultText.Text = $summary
    $script:UICloseButton.Visibility = 'Visible'
    $script:UICloseButton.Focus()
})
$cancelButton.Add_Click({
    $script:UninstallWindow.Close()
})
$closeButton.Add_Click({
    $script:UninstallWindow.Close()
})

$null = $window.ShowDialog()
if ($script:UninstallResult -and $script:UninstallResult.Success -and -not $KeepSelf) {
    Start-SelfDelete -Root $root -ExpectedHashes $selfHashes
}
exit 0
