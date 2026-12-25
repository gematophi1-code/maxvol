$ErrorActionPreference = 'Stop'
$python = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'venv\Scripts\python.exe')).Path
$script = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'backup.py')).Path
& $python $script
if ($LASTEXITCODE -ne 0) { throw 'SSH backup failed. Task was not registered.' }
$action = New-ScheduledTaskAction -Execute $python -Argument ('"' + $script + '"') -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Daily -At '18:00'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
Register-ScheduledTask -TaskName 'MAXVOL-Usage-Backup' -Action $action -Trigger $trigger -Settings $settings
