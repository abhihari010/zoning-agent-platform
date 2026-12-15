# Daily scrape of the next uncovered city into a draft, from the owner's machine (#272).
#
# Local for the same reason as local_weekly_rescrape.ps1: Municode 403s GitHub runners.
# Runs origin/main's scripts from a throwaway worktree; drafts and the ledger of tried
# cities live in the main checkout's .tmp so they persist between runs.
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$wt = Join-Path $env:TEMP "za-daily-new-city"
$logDir = Join-Path $repo ".tmp\new-city-logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
Start-Transcript -Path (Join-Path $logDir "$(Get-Date -Format yyyy-MM-dd).log") -Append | Out-Null

try {
    git -C $repo fetch -q origin
    if (Test-Path $wt) { git -C $repo worktree remove --force $wt }
    git -C $repo worktree add -q --detach $wt origin/main
    python "$wt\scripts\scrape_next_city.py" --output-root "$repo\.tmp\new_city_drafts" --ledger "$repo\.tmp\new_city_ledger.jsonl"
    # Exit 1 is "no city scraped", which the script already reported.
    if ($LASTEXITCODE -gt 1) { throw "scrape_next_city.py exited $LASTEXITCODE" }

    # A clean scrape is the ledger's last line. Finish that city with a headless session,
    # run from the main checkout so its permission rules and live-eval cap apply.
    $last = Get-Content "$repo\.tmp\new_city_ledger.jsonl" -Tail 1 | ConvertFrom-Json
    if ($LASTEXITCODE -eq 0 -and $last.date -eq (Get-Date -Format yyyy-MM-dd) -and $last.status -eq "scraped" -and $last.validation_ok) {
        $id = $last.jurisdiction_id
        Set-Location $repo
        $prompt = "Follow $wt\docs\runbooks\add-a-city.md for $id. Its draft is under $repo\.tmp\new_city_drafts. This is the unattended daily run: nobody can answer questions."
        $report = (claude -p $prompt --permission-mode auto | Out-String).Trim()
        $code = $LASTEXITCODE
        Write-Output $report
        if ($code -ne 0 -or -not $report) { $report = "The session ended early (exit $code); $id may be half done. $report" }
        # PowerShell 5.1 drops double quotes inside native arguments.
        $report = $report.Replace('"', "'")
        gh workflow run notify-owner.yml --repo abhihari010/zoning-agent-platform -f "title=Unattended run finished: $id" -f "body=$report"
    }
}
catch {
    # A crash must reach the owner: see notify-owner.yml.
    Write-Output "FAILED: $_"
    gh workflow run notify-owner.yml --repo abhihari010/zoning-agent-platform -f "title=Daily new-city scrape crashed" -f "body=$_ (log: $logDir on the owner's machine)"
    exit 1
}
finally {
    Set-Location $repo
    if (Test-Path $wt) { git -C $repo worktree remove --force $wt }
    Stop-Transcript | Out-Null
}

# Registered once with (daily 11:00; runs at next login if the machine was off):
#   Register-ScheduledTask -TaskName "ZoningAgent daily new city" `
#     -Action (New-ScheduledTaskAction -Execute powershell.exe -Argument "-NoProfile -ExecutionPolicy Bypass -File `"<repo>\scripts\local_daily_new_city.ps1`"") `
#     -Trigger (New-ScheduledTaskTrigger -Daily -At 11am) `
#     -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 6))
