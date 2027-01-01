param(
    [string]$InstallDir = $PSScriptRoot
)

$ErrorActionPreference = 'Stop'
$keepalive = Join-Path $InstallDir 'battery_keepalive.pyw'
if (-not (Test-Path $keepalive)) {
    throw "找不到 battery_keepalive.pyw：$keepalive"
}

$pythonw = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\pythonw.exe'
if (-not (Test-Path $pythonw)) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { throw '找不到 pythonw.exe，请先安装 Python 3.10+。' }
    $pythonw = $cmd.Source
}

$targetFile = Join-Path $InstallDir 'target_limit.txt'
if (-not (Test-Path $targetFile)) {
    Set-Content -Path $targetFile -Value '80' -Encoding ASCII
}

$startup = [Environment]::GetFolderPath('Startup')
$lnkPath = Join-Path $startup 'MechrevoBatteryKeepAlive.lnk'
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($lnkPath)
$shortcut.TargetPath = $pythonw
$shortcut.Arguments = '"' + $keepalive + '"'
$shortcut.WorkingDirectory = $InstallDir
$shortcut.Description = 'Mechrevo battery charge limit keepalive'
$shortcut.Save()

Write-Host "已创建登录启动快捷方式：$lnkPath"
Write-Host "目标脚本：$keepalive"
Write-Host "需要立即启动请运行：`"$pythonw`" `"$keepalive`""
