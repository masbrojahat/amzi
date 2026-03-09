param(
    [string]$MarkdownPath = ".\amzi.md",
    [int]$TimeoutSeconds = 90,
    [string]$OutputJson = ".\amzi-test-results.json",
    [string]$ExportDir = ".\extracted_commands",
    [switch]$ListOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $MarkdownPath)) {
    Write-Error "File not found: $MarkdownPath"
    exit 2
}

$content = Get-Content -LiteralPath $MarkdownPath -Raw -Encoding UTF8
$lines = $content -split "`r?`n"

$headingRegex = '^(#{1,6})\s+(.*)\s*$'
$fenceRegex = '^```([A-Za-z0-9_-]*)\s*$'
$shellHintRegex = '(\$[A-Za-z_]|Add-Type|New-Object|Invoke-|Write-|Start-|function\s+|class\s+)'

$blocks = @()
$currentHeading = "Document Start"
$inFence = $false
$fenceLang = ""
$blockLines = New-Object System.Collections.Generic.List[string]
$startLine = 0
$index = 0

for ($i = 0; $i -lt $lines.Length; $i++) {
    $line = $lines[$i]
    $lineNumber = $i + 1

    if (-not $inFence -and $line -match $headingRegex) {
        $currentHeading = $Matches[2].Trim()
    }

    if ($line -match $fenceRegex) {
        if (-not $inFence) {
            $inFence = $true
            $fenceLang = ($Matches[1]).ToLowerInvariant()
            $blockLines.Clear()
            $startLine = $lineNumber + 1
        }
        else {
            $inFence = $false
            $index++
            $blockText = ($blockLines -join "`n").TrimEnd() + "`n"
            $lang = if ([string]::IsNullOrWhiteSpace($fenceLang)) { "plain" } else { $fenceLang }
            $runnable = $false
            $reason = ""

            if ([string]::IsNullOrWhiteSpace($blockText)) {
                $reason = "Empty code block"
            }
            elseif ($lang -in @("powershell", "pwsh", "ps1", "ps")) {
                $runnable = $true
                $reason = "PowerShell fenced block"
            }
            elseif ($lang -in @("csharp", "cs", "python", "bash", "shell", "cmd", "yaml", "json")) {
                $reason = "Non-PowerShell language '$lang'"
            }
            elseif ($blockText -match $shellHintRegex) {
                $runnable = $true
                $reason = "Unlabeled block with PowerShell-like syntax"
            }
            else {
                $reason = "Not recognized as runnable PowerShell"
            }

            $blocks += [PSCustomObject]@{
                Index     = $index
                Heading   = $currentHeading
                Language  = $lang
                StartLine = $startLine
                EndLine   = $lineNumber - 1
                Content   = $blockText
                Runnable  = $runnable
                Reason    = $reason
            }
            $fenceLang = ""
            $blockLines.Clear()
        }
        continue
    }

    if ($inFence) {
        [void]$blockLines.Add($line)
    }
}

Write-Host "Discovered code blocks:"
foreach ($b in $blocks) {
    $marker = if ($b.Runnable) { "RUN " } else { "SKIP" }
    Write-Host ("[{0}] #{1:D2} {2} (lang={3}, lines={4}-{5}) - {6}" -f $marker, $b.Index, $b.Heading, $b.Language, $b.StartLine, $b.EndLine, $b.Reason)
}

if ($ListOnly) {
    exit 0
}

$runnableBlocks = $blocks | Where-Object { $_.Runnable }
$skippedBlocks = $blocks | Where-Object { -not $_.Runnable }

if (-not $runnableBlocks) {
    Write-Error "No runnable PowerShell blocks found."
    exit 1
}

$resolvedExportDir = [System.IO.Path]::GetFullPath($ExportDir)
[System.IO.Directory]::CreateDirectory($resolvedExportDir) | Out-Null
$exportedCommands = @()
foreach ($block in $runnableBlocks) {
    $safeHeading = ($block.Heading -replace '[^A-Za-z0-9._ -]', '').Trim()
    $safeHeading = ($safeHeading -replace '\s+', '-')
    if ([string]::IsNullOrWhiteSpace($safeHeading)) {
        $safeHeading = "untitled"
    }
    if ($safeHeading.Length -gt 60) {
        $safeHeading = $safeHeading.Substring(0, 60)
    }
    $fileName = "{0:D2}-{1}.ps1" -f $block.Index, $safeHeading
    $scriptPath = [System.IO.Path]::Combine($resolvedExportDir, $fileName)

    $scriptBody = @"
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
# Block $($block.Index) from: $($block.Heading)
$($block.Content)
"@

    [System.IO.File]::WriteAllText($scriptPath, $scriptBody, [System.Text.Encoding]::UTF8)
    $exportedCommands += [PSCustomObject]@{
        index      = $block.Index
        heading    = $block.Heading
        line_range = "$($block.StartLine)-$($block.EndLine)"
        path       = $scriptPath
    }
}
Write-Host ""
Write-Host "Exported runnable commands: $($exportedCommands.Count) -> $resolvedExportDir"

$results = @()

foreach ($block in $runnableBlocks) {
    Write-Host ""
    Write-Host ("--- Running #{0:D2}: {1} ---" -f $block.Index, $block.Heading)
    $scriptInfo = $exportedCommands | Where-Object { $_.index -eq $block.Index } | Select-Object -First 1
    $scriptPath = $scriptInfo.path

    $start = Get-Date
    $stdoutPath = "$scriptPath.stdout.txt"
    $stderrPath = "$scriptPath.stderr.txt"
    $status = "FAIL"
    $exitCode = $null
    $stdout = ""
    $stderr = ""

    try {
        $process = Start-Process -FilePath "powershell.exe" `
            -ArgumentList @("-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", $scriptPath) `
            -PassThru -Wait:$false -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath

        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            try { $process.Kill($true) } catch {}
            $status = "TIMEOUT"
            $stderr = "Timed out after $TimeoutSeconds seconds."
        }
        else {
            $exitCode = $process.ExitCode
            $status = if ($exitCode -eq 0) { "PASS" } else { "FAIL" }
        }

        if (Test-Path $stdoutPath) { $stdout = Get-Content -LiteralPath $stdoutPath -Raw -ErrorAction SilentlyContinue }
        if (Test-Path $stderrPath) {
            $stderrFile = Get-Content -LiteralPath $stderrPath -Raw -ErrorAction SilentlyContinue
            if ($stderrFile) {
                if ($stderr) { $stderr = $stderr + "`n" + $stderrFile } else { $stderr = $stderrFile }
            }
        }
    }
    finally {
        $duration = [Math]::Round(((Get-Date) - $start).TotalSeconds, 2)
        $results += [PSCustomObject]@{
            index        = $block.Index
            heading      = $block.Heading
            language     = $block.Language
            line_range   = "$($block.StartLine)-$($block.EndLine)"
            status       = $status
            exit_code    = $exitCode
            duration_sec = $duration
            script_path  = $scriptPath
            stdout       = $stdout
            stderr       = $stderr
            reason       = $block.Reason
        }

        Write-Host ("Result: {0} (exit={1}, {2}s)" -f $status, $exitCode, $duration)
        if ($stdout.Trim()) {
            Write-Host "STDOUT:"
            Write-Host $stdout.TrimEnd()
        }
        if ($stderr.Trim()) {
            Write-Host "STDERR:"
            Write-Host $stderr.TrimEnd()
        }
        Remove-Item -LiteralPath $stdoutPath -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $stderrPath -Force -ErrorAction SilentlyContinue
    }
}

$passed = @($results | Where-Object { $_.status -eq "PASS" }).Count
$failed = @($results | Where-Object { $_.status -eq "FAIL" }).Count
$timedOut = @($results | Where-Object { $_.status -eq "TIMEOUT" }).Count

Write-Host ""
Write-Host "=== Execution Summary ==="
Write-Host "Total runnable blocks: $($results.Count)"
Write-Host "Passed: $passed"
Write-Host "Failed: $failed"
Write-Host "Timed out: $timedOut"
Write-Host "Skipped: $($skippedBlocks.Count)"

$payload = [PSCustomObject]@{
    source_markdown    = (Resolve-Path -LiteralPath $MarkdownPath).Path
    generated_at_epoch = [int][DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    results            = $results
    exported_commands  = $exportedCommands
    skipped            = @(
        foreach ($s in $skippedBlocks) {
            [PSCustomObject]@{
                index      = $s.Index
                heading    = $s.Heading
                language   = $s.Language
                line_range = "$($s.StartLine)-$($s.EndLine)"
                reason     = $s.Reason
            }
        }
    )
}

$payload | ConvertTo-Json -Depth 8 | Out-File -LiteralPath $OutputJson -Encoding UTF8
Write-Host ""
Write-Host "Detailed JSON report written to: $OutputJson"

if ($failed -gt 0 -or $timedOut -gt 0) { exit 1 } else { exit 0 }
