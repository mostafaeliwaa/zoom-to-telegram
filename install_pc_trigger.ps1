# Creates the Windows scheduled tasks that ask GitHub to run the timetable check
# every 10 minutes after each teaching session, until that session's video is sent.
# Each run starts, makes two or three small requests and exits. Remove them with:
#   Get-ScheduledTask -TaskName "Zoom to Telegram*" | Unregister-ScheduledTask -Confirm:$false

$ErrorActionPreference = "Stop"
$dir = Join-Path $env:LOCALAPPDATA "zoom-to-telegram"
New-Item -ItemType Directory -Force $dir | Out-Null
Copy-Item (Join-Path $PSScriptRoot "pc\trigger.ps1") (Join-Path $dir "trigger.ps1") -Force

# A .vbs launcher so no console window flashes on screen.
$vbs = Join-Path $dir "trigger.vbs"
$line = 'CreateObject("WScript.Shell").Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -File """ & ' +
        'CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName) & ' +
        '"\trigger.ps1"" -Start " & WScript.Arguments(0), 0, False'
Set-Content -Path $vbs -Value $line -Encoding ASCII

function Add-Window($name, $days, $at, $minutes) {
    $t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $at
    $t.Repetition = (New-ScheduledTaskTrigger -Once -At $at -RepetitionInterval (New-TimeSpan -Minutes 10) `
        -RepetitionDuration (New-TimeSpan -Minutes $minutes)).Repetition
    $action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument ('"' + $vbs + '" ' + $at)
    $settings = New-ScheduledTaskSettingsSet -RunOnlyIfNetworkAvailable -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
    Register-ScheduledTask -TaskName "Zoom to Telegram ($name)" -Action $action -Trigger $t -Settings $settings `
        -Description "Asks GitHub to send finished Zoom recordings to Telegram" -Force | Out-Null
    Write-Host "created: Zoom to Telegram ($name)  $($days -join ',') from $at for $minutes min"
}

Add-Window "7.30 sessions" Sunday, Tuesday "20:40" 110                        # sessions ending about 8:45 pm
Add-Window "9.30 sessions" Saturday, Sunday, Tuesday, Wednesday "23:00" 150   # sessions ending 11 to 11:30 pm
Add-Window "Friday session" Friday "11:15" 135                                # session ending about 11:30 am
