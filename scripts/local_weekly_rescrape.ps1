# Weekly rescrape of due live Municode packs, run from the owner's machine (#268).
#
# Municode's Cloudflare challenge 403s GitHub-hosted runners (run 49357131502),
# so the Source Rescrape workflow can't do this. A Windows scheduled task runs
# this script instead; see the Register-ScheduledTask line at the bottom.
#
# Works in a throwaway worktree of origin/main, so the main checkout is never
# touched. Opens a PR as the logged-in gh user, so CI runs normally on it.
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$wt = Join-Path $env:TEMP "za-weekly-rescrape"
$logDir = Join-Path $repo ".tmp\rescrape-logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$stamp = Get-Date -Format "yyyy-MM-dd"
Start-Transcript -Path (Join-Path $logDir "$stamp.log") -Append | Out-Null

try {
    git -C $repo fetch -q origin
    if (Test-Path $wt) { git -C $repo worktree remove --force $wt }
    git -C $repo worktree add -q --detach $wt origin/main

    # A failed pack doesn't stop the others; the summary table records it.
    python "$wt\scripts\rescrape_due_packs.py" --summary "$wt\rescrape-summary.md"

    $failedPacks = $LASTEXITCODE -ne 0

    if (-not (git -C $wt status --porcelain apps/api/app/data/source_packs)) {
        if ($failedPacks) { throw "A pack failed to rescrape and none changed." }
        Write-Output "No pack changed."
        return
    }
    python "$wt\scripts\validate_source_packs.py"
    if ($LASTEXITCODE -ne 0) { throw "Pack validation failed; no PR opened." }

    $branch = "data/scheduled-rescrape-$stamp"
    git -C $wt checkout -q -b $branch
    git -C $wt add apps/api/app/data/source_packs
    git -C $wt commit -q -m "data(sources): scheduled rescrape $stamp"
    git -C $wt push -q -u origin $branch
    if ($LASTEXITCODE -ne 0) {
        $keepBranch = $true
        throw "The push failed. The work is kept on the local branch $branch."
    }
    $body = (Get-Content "$wt\rescrape-summary.md" -Raw) + "`nRescraped by ``scripts/local_weekly_rescrape.ps1`` and merged with ``refresh_source_pack.py`` (URL-matched, curation kept, ``jurisdictions.json`` untouched). Merging fires Production Reindex."
    Set-Content -Path "$wt\pr-body.md" -Value $body -Encoding utf8
    gh pr create --repo abhihari010/zoning-agent-platform --base main --head $branch --title "data(sources): scheduled rescrape $stamp" --body-file "$wt\pr-body.md"
    if ($failedPacks) { throw "Some packs failed to rescrape; the PR has the rest. See its table." }
}
catch {
    # A crash must reach the owner: see notify-owner.yml.
    Write-Output "FAILED: $_"
    gh workflow run notify-owner.yml --repo abhihari010/zoning-agent-platform -f "title=Weekly rescrape failed" -f "body=$_ (log: $logDir on the owner's machine)"
    exit 1
}
finally {
    Set-Location $repo
    if (Test-Path $wt) { git -C $repo worktree remove --force $wt }
    if ($branch -and -not $keepBranch) { git -C $repo branch -q -D $branch }  # pushed already; keep local refs clean
    Stop-Transcript | Out-Null
}

# Registered once with (Mondays 09:00; runs at next login if the machine was off):
#   Register-ScheduledTask -TaskName "ZoningAgent weekly rescrape" `
#     -Action (New-ScheduledTaskAction -Execute powershell.exe -Argument "-NoProfile -ExecutionPolicy Bypass -File `"<repo>\scripts\local_weekly_rescrape.ps1`"") `
#     -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At 9am) `
#     -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 3))
