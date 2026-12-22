# Echo-VC worker: register the boot task (idempotent). Run as admin on the GPU PC.
#   .\install-task.ps1                 # task runs as the current user
#   .\install-task.ps1 -User someone   # or as another local account
# The worker only makes outgoing connections, so no firewall rule is needed.
param([string]$User = $env:USERNAME)
$ErrorActionPreference = 'Stop'
$account = "$env:COMPUTERNAME\$User"
if (-not (Test-Path 'C:\Echo-VC\worker.env')) { throw 'Create C:\Echo-VC\worker.env first (ECHO_VC_URL + ECHO_VC_WORKER_TOKEN).' }
# the token file (worker account: read only) and the folder (worker account writes only work\, voices\, worker.log)
& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root 'C:\Echo-VC' -Account $account
$act  = New-ScheduledTaskAction -Execute 'C:\Echo-VC\serve-worker.cmd'
$trig = New-ScheduledTaskTrigger -AtStartup
# S4U: runs without anybody signed in and without storing a password; Limited: no administrator rights
$prin = New-ScheduledTaskPrincipal -UserId $account -LogonType S4U -RunLevel Limited
$set  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'Echo-VC Worker' -Action $act -Trigger $trig -Principal $prin -Settings $set -Force | Out-Null
Start-ScheduledTask -TaskName 'Echo-VC Worker'
"installed (runs as $account)"
