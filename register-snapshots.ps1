$ErrorActionPreference = 'Stop'
$python = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'venv\Scripts\pythonw.exe')).Path
$script = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'full_backup.py')).Path
$name = 'MAXVOL-Recovery-Backup'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $python -Argument ('"' + $script + '"') -WorkingDirectory $PSScriptRoot
$triggers = @(New-ScheduledTaskTrigger -AtLogOn -User $user)
foreach ($time in '08:30', '14:30', '18:05', '23:30') {
    $triggers += New-ScheduledTaskTrigger -Daily -At $time
}
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 4) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Principal $principal -Settings $settings -Description 'Verify and store encrypted MAXVOL snapshots from VPS'
Start-ScheduledTask -TaskName $name
