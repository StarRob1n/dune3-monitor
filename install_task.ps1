# 猫眼《沙丘3》IMAX 开票监测器 —— 开机自启（可选）
#
# 用法（右键“使用 PowerShell 运行”，或在管理员 PowerShell 中执行）：
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1
# 卸载：
#   powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Uninstall
#
# 说明：
#   - 只在当前用户登录时启动，不写入系统级服务。
#   - 任务名 MaoyanDune3Monitor，可在“任务计划程序”里查看/删除。
#   - 若公司/学校电脑禁用了计划任务，会报“拒绝访问”，此时用 start.bat 手动启动即可。

param([switch]$Uninstall)

$ErrorActionPreference = "Stop"
$TaskName = "MaoyanDune3Monitor"
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "已删除计划任务 $TaskName"
    exit 0
}

$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) {
    Write-Host "找不到 pythonw.exe，请先把 Python 加入 PATH。" -ForegroundColor Red
    exit 1
}

$action = New-ScheduledTaskAction -Execute $pythonw `
    -Argument "`"$Dir\monitor.py`"" -WorkingDirectory $Dir
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 5) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Description "猫眼《沙丘3》IMAX 开票监测（pythonw 常驻）" -Force | Out-Null

Write-Host "已注册计划任务 $TaskName：登录 Windows 后自动启动。"
Write-Host "立即启动一次：Start-ScheduledTask -TaskName $TaskName"
