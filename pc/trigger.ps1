# Run by Windows Task Scheduler every 10 minutes inside a session window.
# Asks GitHub to run the timetable check, unless a check that started in this
# window already reported that every due session is sent. No video touches this PC.
param([Parameter(Mandatory)][string]$Start)   # window start, local time, "HH:mm"

$repo = "mostafaeliwaa/zoom-to-telegram"
$windowStart = [datetime]::Today.Add([timespan]::Parse($Start))
if ($windowStart -gt (Get-Date)) { $windowStart = $windowStart.AddDays(-1) }

$json = gh run list -R $repo --workflow auto.yml --limit 1 --json databaseId,createdAt,status
if ($LASTEXITCODE -eq 0 -and $json) {
    $run = $json | ConvertFrom-Json | Select-Object -First 1
    if ($run -and ([datetime]$run.createdAt).ToLocalTime() -ge $windowStart) {
        if ($run.status -ne "completed") { exit 0 }          # a check is already queued or running
        $done = gh api "repos/$repo/actions/runs/$($run.databaseId)/jobs" --jq '.jobs[0].steps[] | select(.name == \"all-sent\") | .conclusion'
        if ($done -eq "success") { exit 0 }                  # sent: nothing more to do in this window
    }
}
gh workflow run auto.yml -R $repo
