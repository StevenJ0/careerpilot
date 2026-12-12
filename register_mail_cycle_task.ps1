# CareerPilot stage E: register (or remove) the scheduled task for the email cycle. Run in PowerShell as the owner.
#   .\register_mail_cycle_task.ps1 -Mode TEST          register; the cycle runs WITHOUT --send (proposals dry-run)
#   .\register_mail_cycle_task.ps1 -Mode PRODUCTION    register; the cycle runs WITH --send
#   .\register_mail_cycle_task.ps1 -Unregister         remove the task
# Registering again overwrites the task (-Force). The project never runs this script itself.
param(
  [ValidateSet('TEST','PRODUCTION')][string]$Mode = 'TEST',
  [switch]$Unregister
)
$ErrorActionPreference = 'Stop'
$taskName = 'CareerPilot_MailCycle'

function Get-CycleArguments([string]$Mode) {
  if ($Mode -eq 'PRODUCTION') { '--cycle --send' } else { '--cycle' }
}

if ($Unregister) {
  if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    'Tugas dihapus.'
  } else {
    'Tugas tidak terdaftar.'
  }
  return
}

$project = $PSScriptRoot
$python  = Join-Path $project '.venv\Scripts\python.exe'
$folder  = Join-Path $env:LOCALAPPDATA 'careerpilot-mail-cycle'
New-Item -ItemType Directory -Force -Path $folder | Out-Null
# Task Scheduler cannot set environment variables, so a small hidden wrapper does (like Hermes_Gateway.vbs).
# Run(..., 0, True): hidden window, waits for the runner and returns its exit code as the task result.
$wrapper = Join-Path $folder 'run_mail_cycle.vbs'
@(
  'Option Explicit',
  'Dim sh',
  'Set sh = CreateObject("WScript.Shell")',
  "sh.Environment(`"PROCESS`").Item(`"CAREERPILOT_TOOL_ENV`") = `"$Mode`"",
  "sh.CurrentDirectory = `"$project`"",
  "WScript.Quit sh.Run(`"`"`"$python`"`" -B careerpilot_mail_cycle.py $(Get-CycleArguments $Mode)`", 0, True)"
) | Set-Content -Path $wrapper -Encoding ASCII

if ((Get-TimeZone).BaseUtcOffset.TotalHours -ne 7) {
  Write-Warning 'Zona waktu komputer bukan WIB (UTC+7): jendela 07:00-22:00 mengikuti jam komputer.'
}

$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$wrapper`"" -WorkingDirectory $project
# Every 3 hours from 07:00 for 15 hours (07:00 ... 22:00), every day.
$trigger = New-ScheduledTaskTrigger -Daily -At '07:00'
$trigger.Repetition = (New-ScheduledTaskTrigger -Once -At '07:00' -RepetitionInterval (New-TimeSpan -Hours 3) -RepetitionDuration (New-TimeSpan -Hours 15)).Repetition
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -Hidden
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
  -Description "CareerPilot email cycle ($Mode)" -Force
