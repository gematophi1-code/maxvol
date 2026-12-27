$ErrorActionPreference = 'Stop'
$python = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'venv\Scripts\pythonw.exe')).Path
$testPython = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'venv\Scripts\python.exe')).Path
$script = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'backup.py')).Path
& $testPython $script
if ($LASTEXITCODE -ne 0) { throw 'SSH backup failed. Task was not registered.' }
$action = New-ScheduledTaskAction -Execute $python -Argument ('"' + $script + '"') -WorkingDirectory $PSScriptRoot
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$daily = New-ScheduledTaskTrigger -Daily -At '18:00'
$loginTrigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName 'MAXVOL-Usage-Backup' -Action $action -Trigger @($daily,$loginTrigger) -Principal $principal -Settings $settings -Description 'MAXVOL VPS daily anonymous usage backup over SSH'
