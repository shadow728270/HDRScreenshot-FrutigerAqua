#Requires -Version 5.1
<#
.SYNOPSIS
    Offline behavioral stub tests for the Prismwake v0.3.0 GitHub Release publish step.
.DESCRIPTION
    Extracts the exact PowerShell script from the "Publish Prismwake.exe and Prismwake.exe.sha256
    to GitHub Release (Tag push only)" step in .github/workflows/build-windows.yml, substitutes
    every GitHub Actions expression with isolated temporary values (including paths with spaces),
    rejects any leftover Actions expressions, isolates RUNNER_TEMP and PATH so only the stub
    gh.cmd can execute, and verifies all release lookup, mixed-output, fail-closed, argument,
    and retry scenarios without contacting GitHub.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$wfGh = Join-Path $repoRoot ".github\workflows\build-windows.yml"
$wfRoot = Join-Path $repoRoot "build-windows.yml"

$wfGhText = Get-Content -LiteralPath $wfGh -Raw -Encoding UTF8
$wfRootText = Get-Content -LiteralPath $wfRoot -Raw -Encoding UTF8
if ($wfGhText -ne $wfRootText) {
    throw "Workflow drift: .github/workflows/build-windows.yml differs from build-windows.yml"
}

function Extract-PublishStepScript {
    param([string]$YamlText)
    $lines = $YamlText -split "`r?`n"
    $inStep = $false
    $inRun = $false
    $runIndent = -1
    $scriptLines = New-Object System.Collections.Generic.List[string]
    foreach ($line in $lines) {
        if (-not $inStep) {
            if ($line -match '^\s*-\s+name:\s*Publish Prismwake\.exe and Prismwake\.exe\.sha256 to GitHub Release \(Tag push only\)\s*$') {
                $inStep = $true
            }
            continue
        }
        if (-not $inRun) {
            if ($line -match '^(\s*)run:\s*\|\s*$') {
                $inRun = $true
                $runIndent = $Matches[1].Length + 2
            }
            continue
        }
        if ($line -match '^\s*$') {
            $scriptLines.Add("")
            continue
        }
        $leadingSpaces = ($line -replace '^(\s*).*$', '$1').Length
        if ($leadingSpaces -lt $runIndent) {
            break
        }
        $scriptLines.Add($line.Substring($runIndent))
    }
    if ($scriptLines.Count -eq 0) {
        throw "Could not extract Publish step script from workflow YAML."
    }
    return ($scriptLines -join "`n")
}

$rawStepScript = Extract-PublishStepScript -YamlText $wfGhText

$stubGhPs1 = @'
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$ArgsList)
$logFile = $env:PRISMWAKE_STUB_GH_LOG
$mode = $env:PRISMWAKE_STUB_GH_MODE
$stateFile = $env:PRISMWAKE_STUB_GH_STATE

$record = [PSCustomObject]@{
    args = @($ArgsList)
    line = ($ArgsList -join " ")
}
Add-Content -LiteralPath $logFile -Value ($record | ConvertTo-Json -Compress) -Encoding UTF8

$sub1 = if ($ArgsList.Count -ge 1) { $ArgsList[0] } else { "" }
$sub2 = if ($ArgsList.Count -ge 2) { $ArgsList[1] } else { "" }

if ($sub1 -eq "repo" -and $sub2 -eq "view") {
    switch ($mode) {
        "repo_missing" {
            [Console]::Error.WriteLine("GraphQL: Could not resolve to a Repository with the name 'example/prismwake'. repository not found")
            exit 1
        }
        "auth_failure_401" {
            [Console]::Error.WriteLine("HTTP 401: Bad credentials")
            exit 1
        }
        "auth_token_not_found" {
            [Console]::Error.WriteLine("authentication token not found")
            exit 1
        }
        "repo_network_error" {
            [Console]::Error.WriteLine("Post https://api.github.com/graphql: dial tcp: connection timed out")
            exit 1
        }
        default {
            Write-Output '{"nameWithOwner":"example/prismwake"}'
            exit 0
        }
    }
}

if ($sub1 -eq "release" -and $sub2 -eq "view") {
    switch ($mode) {
        "genuine_absence" {
            [Console]::Error.WriteLine("release not found")
            exit 1
        }
        "existing_release" {
            Write-Output '{"tagName":"v0.3.0"}'
            exit 0
        }
        "generic_http_404" {
            [Console]::Error.WriteLine("HTTP 404: Not Found (https://api.github.com/repos/example/private)")
            exit 1
        }
        "view_repo_not_found" {
            [Console]::Error.WriteLine("repository not found")
            exit 1
        }
        "view_auth_not_found" {
            [Console]::Error.WriteLine("authentication token not found")
            exit 1
        }
        "network_timeout" {
            [Console]::Error.WriteLine("connection timed out")
            exit 1
        }
        "mixed_auth_then_release_not_found" {
            [Console]::Error.WriteLine("HTTP 401: Bad credentials")
            [Console]::Error.WriteLine("release not found")
            exit 1
        }
        "mixed_release_not_found_then_timeout" {
            [Console]::Error.WriteLine("release not found")
            [Console]::Error.WriteLine("connection timed out")
            exit 1
        }
        "failed_create" {
            [Console]::Error.WriteLine("release not found")
            exit 1
        }
        "failed_upload" {
            Write-Output '{"tagName":"v0.3.0"}'
            exit 0
        }
        "failed_edit" {
            Write-Output '{"tagName":"v0.3.0"}'
            exit 0
        }
        "retry_flow" {
            if (Test-Path -LiteralPath $stateFile) {
                Write-Output '{"tagName":"v0.3.0"}'
                exit 0
            } else {
                [Console]::Error.WriteLine("release not found")
                exit 1
            }
        }
        default {
            [Console]::Error.WriteLine("unexpected stub mode: $mode")
            exit 1
        }
    }
}

if ($sub1 -eq "release" -and $sub2 -eq "create") {
    if ($mode -eq "failed_create") {
        [Console]::Error.WriteLine("HTTP 422: Validation Failed")
        exit 1
    }
    if ($mode -eq "retry_flow") {
        Set-Content -LiteralPath $stateFile -Value "created" -Encoding UTF8
    }
    exit 0
}

if ($sub1 -eq "release" -and $sub2 -eq "upload") {
    if ($mode -eq "failed_upload") {
        [Console]::Error.WriteLine("HTTP 500: Internal Server Error")
        exit 1
    }
    exit 0
}

if ($sub1 -eq "release" -and $sub2 -eq "edit") {
    if ($mode -eq "failed_edit") {
        [Console]::Error.WriteLine("HTTP 502: Bad Gateway")
        exit 1
    }
    exit 0
}

[Console]::Error.WriteLine("Unhandled stub gh invocation: $($ArgsList -join ' ')")
exit 1
'@

function Invoke-PublishScenario {
    param(
        [string]$Mode,
        [string]$WorkDir,
        [string]$StateFile
    )
    $stubDir = Join-Path $WorkDir "stub bin"
    New-Item -ItemType Directory -Force -Path $stubDir | Out-Null
    $distDir = Join-Path $WorkDir "dist"
    New-Item -ItemType Directory -Force -Path $distDir | Out-Null
    $runnerTempDir = Join-Path $WorkDir "runner temp dir"
    New-Item -ItemType Directory -Force -Path $runnerTempDir | Out-Null

    $fakeExe = Join-Path $distDir "Prismwake.exe"
    $fakeSha = Join-Path $distDir "Prismwake.exe.sha256"
    $shaHex = "a" * 64
    [System.IO.File]::WriteAllBytes($fakeExe, [byte[]](0x4D, 0x5A, 0x90, 0x00))
    Set-Content -LiteralPath $fakeSha -Value "$shaHex  Prismwake.exe" -Encoding UTF8

    $stubPs1Path = Join-Path $stubDir "gh_stub.ps1"
    Set-Content -LiteralPath $stubPs1Path -Value $stubGhPs1 -Encoding UTF8

    $psExe = (Get-Process -Id $PID).Path
    $psDir = Split-Path -Parent $psExe
    $stubCmdPath = Join-Path $stubDir "gh.cmd"
    $cmdBody = "@echo off`r`n`"$psExe`" -NoProfile -ExecutionPolicy Bypass -File `"$stubPs1Path`" %*`r`nexit /b %ERRORLEVEL%`r`n"
    Set-Content -LiteralPath $stubCmdPath -Value $cmdBody -Encoding ASCII

    $logFile = Join-Path $WorkDir "gh_calls.jsonl"
    if (Test-Path -LiteralPath $logFile) { Remove-Item -LiteralPath $logFile -Force }

    # Substitute all GitHub Actions expressions literally and reject any leftover ${{ ... }}
    $substMap = [ordered]@{
        'steps.meta.outputs.tag_name'          = 'v0.3.0'
        'steps.meta.outputs.app_version'       = '0.3.0'
        'steps.verify_exe.outputs.prismwake_exe' = $fakeExe
        'steps.verify_exe.outputs.sha256'      = $shaHex
        'steps.verify_exe.outputs.size_bytes'  = '4'
        'github.repository'                    = 'example/prismwake'
    }
    $renderedScript = $rawStepScript
    foreach ($k in $substMap.Keys) {
        $rx = '\$\{\{\s*' + [regex]::Escape($k) + '\s*\}\}'
        $val = $substMap[$k]
        $renderedScript = [regex]::Replace($renderedScript, $rx, $val.Replace('$', '$$'))
    }
    if ($renderedScript -match '\$\{\{') {
        throw "Unsubstituted GitHub Actions expression remained in rendered Publish step script!"
    }

    $stepFile = Join-Path $WorkDir "run_step.ps1"
    Set-Content -LiteralPath $stepFile -Value $renderedScript -Encoding UTF8

    # Snapshot and isolate environment: clean shell with no GITHUB_*/RUNNER_* variables except isolated RUNNER_TEMP
    $savedEnv = @{}
    $keysToSave = @("PATH", "RUNNER_TEMP", "PRISMWAKE_STUB_GH_MODE", "PRISMWAKE_STUB_GH_LOG", "PRISMWAKE_STUB_GH_STATE")
    foreach ($ev in Get-ChildItem Env:) {
        if ($ev.Name -like "GITHUB_*" -or $ev.Name -like "RUNNER_*") {
            $keysToSave += $ev.Name
        }
    }
    foreach ($k in ($keysToSave | Select-Object -Unique)) {
        $item = Get-Item -Path "Env:$k" -ErrorAction SilentlyContinue
        $savedEnv[$k] = if ($null -ne $item) { $item.Value } else { $null }
    }

    try {
        foreach ($k in ($savedEnv.Keys | Where-Object { $_ -like "GITHUB_*" -or $_ -like "RUNNER_*" })) {
            Remove-Item -Path "Env:$k" -ErrorAction SilentlyContinue
        }
        $env:RUNNER_TEMP = $runnerTempDir
        $env:PATH = "$stubDir$([System.IO.Path]::PathSeparator)$psDir"
        $env:PRISMWAKE_STUB_GH_MODE = $Mode
        $env:PRISMWAKE_STUB_GH_LOG = $logFile
        $env:PRISMWAKE_STUB_GH_STATE = $StateFile

        # Ensure the stub is the ONLY gh command resolvable in this isolated environment
        $ghCmds = @(Get-Command gh -All -ErrorAction Stop)
        if ($ghCmds.Count -ne 1 -or $ghCmds[0].Source -ine $stubCmdPath) {
            throw "Isolated PATH check failed: expected only '$stubCmdPath', got '$(($ghCmds | ForEach-Object { $_.Source }) -join ', ')'"
        }

        Push-Location $WorkDir
        try {
            $output = & $psExe -NoProfile -ExecutionPolicy Bypass -File $stepFile 2>&1
            $exitCode = $LASTEXITCODE
        } finally {
            Pop-Location
        }
    } finally {
        foreach ($k in $savedEnv.Keys) {
            if ($null -eq $savedEnv[$k]) {
                Remove-Item -Path "Env:$k" -ErrorAction SilentlyContinue
            } else {
                Set-Item -Path "Env:$k" -Value $savedEnv[$k]
            }
        }
    }

    $records = @()
    if (Test-Path -LiteralPath $logFile) {
        foreach ($ln in (Get-Content -LiteralPath $logFile -Encoding UTF8 | Where-Object { $_.Trim() -ne "" })) {
            $records += ($ln | ConvertFrom-Json)
        }
    }
    return [PSCustomObject]@{
        ExitCode      = $exitCode
        Records       = $records
        Calls         = @($records | ForEach-Object { $_.line })
        FakeExeArg    = "$fakeExe#Prismwake.exe"
        FakeShaArg    = "dist\Prismwake.exe.sha256#Prismwake.exe.sha256"
        RunnerTempDir = $runnerTempDir
        Output        = ($output | Out-String)
    }
}

$tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("prismwake gh stubs " + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $tmpRoot | Out-Null

$failures = New-Object System.Collections.Generic.List[string]
function Assert-Case {
    param([string]$Name, [bool]$Condition, [string]$Detail)
    if ($Condition) {
        Write-Host "PASS $Name"
    } else {
        Write-Host "FAIL $Name :: $Detail"
        $failures.Add("$Name ($Detail)")
    }
}

try {
    $cases = @(
        @{ Mode = "genuine_absence";                     ExpectExit = 0; MustHave = @("repo view", "release view", "release create"); MustNot = @("release upload", "release edit"); CheckAssets = "release create" },
        @{ Mode = "existing_release";                    ExpectExit = 0; MustHave = @("repo view", "release view", "release upload", "release edit"); MustNot = @("release create"); CheckAssets = "release upload" },
        @{ Mode = "repo_missing";                        ExpectExit = 1; MustHave = @("repo view"); MustNot = @("release view", "release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "auth_failure_401";                    ExpectExit = 1; MustHave = @("repo view"); MustNot = @("release view", "release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "auth_token_not_found";                ExpectExit = 1; MustHave = @("repo view"); MustNot = @("release view", "release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "repo_network_error";                  ExpectExit = 1; MustHave = @("repo view"); MustNot = @("release view", "release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "generic_http_404";                    ExpectExit = 1; MustHave = @("repo view", "release view"); MustNot = @("release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "view_repo_not_found";                 ExpectExit = 1; MustHave = @("repo view", "release view"); MustNot = @("release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "view_auth_not_found";                 ExpectExit = 1; MustHave = @("repo view", "release view"); MustNot = @("release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "network_timeout";                     ExpectExit = 1; MustHave = @("repo view", "release view"); MustNot = @("release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "mixed_auth_then_release_not_found";   ExpectExit = 1; MustHave = @("repo view", "release view"); MustNot = @("release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "mixed_release_not_found_then_timeout";ExpectExit = 1; MustHave = @("repo view", "release view"); MustNot = @("release create", "release upload", "release edit"); CheckAssets = $null },
        @{ Mode = "failed_create";                       ExpectExit = 1; MustHave = @("repo view", "release view", "release create"); MustNot = @("release upload", "release edit"); CheckAssets = "release create" },
        @{ Mode = "failed_upload";                       ExpectExit = 1; MustHave = @("repo view", "release view", "release upload"); MustNot = @("release create", "release edit"); CheckAssets = "release upload" },
        @{ Mode = "failed_edit";                         ExpectExit = 1; MustHave = @("repo view", "release view", "release upload", "release edit"); MustNot = @("release create"); CheckAssets = "release upload" }
    )

    foreach ($c in $cases) {
        $wd = Join-Path $tmpRoot ("case " + $c.Mode)
        New-Item -ItemType Directory -Force -Path $wd | Out-Null
        $res = Invoke-PublishScenario -Mode $c.Mode -WorkDir $wd -StateFile (Join-Path $wd "state.txt")
        $exitOk = ($c.ExpectExit -eq 0 -and $res.ExitCode -eq 0) -or ($c.ExpectExit -ne 0 -and $res.ExitCode -ne 0)
        $joined = $res.Calls -join " | "
        $haveOk = $true
        foreach ($m in $c.MustHave) {
            if (-not ($res.Calls | Where-Object { $_ -like "$m*" })) { $haveOk = $false }
        }
        $notOk = $true
        foreach ($m in $c.MustNot) {
            if ($res.Calls | Where-Object { $_ -like "$m*" }) { $notOk = $false }
        }
        $assetsOk = $true
        if ($null -ne $c.CheckAssets) {
            $mutRec = @($res.Records | Where-Object { $_.line -like "$($c.CheckAssets)*" }) | Select-Object -First 1
            if ($null -eq $mutRec) {
                $assetsOk = $false
            } else {
                $argsArr = @($mutRec.args)
                if (($argsArr -notcontains $res.FakeExeArg) -or ($argsArr -notcontains $res.FakeShaArg)) {
                    $assetsOk = $false
                }
            }
        }
        Assert-Case -Name $c.Mode -Condition ($exitOk -and $haveOk -and $notOk -and $assetsOk) -Detail "exit=$($res.ExitCode) assetsOk=$assetsOk calls=[$joined]"
    }

    # Retry scenario: Run 1 creates release with fake EXE + sidecar; Run 2 uploads + edits without calling create again
    $retryDir = Join-Path $tmpRoot "case retry flow"
    New-Item -ItemType Directory -Force -Path $retryDir | Out-Null
    $retryState = Join-Path $retryDir "state.txt"
    $r1 = Invoke-PublishScenario -Mode "retry_flow" -WorkDir $retryDir -StateFile $retryState
    $r2 = Invoke-PublishScenario -Mode "retry_flow" -WorkDir $retryDir -StateFile $retryState
    $r1Create = @($r1.Records | Where-Object { $_.line -like "release create*" }) | Select-Object -First 1
    $r2Upload = @($r2.Records | Where-Object { $_.line -like "release upload*" }) | Select-Object -First 1
    $r1Ok = ($r1.ExitCode -eq 0) -and ($null -ne $r1Create) -and (@($r1Create.args) -contains $r1.FakeExeArg) -and (@($r1Create.args) -contains $r1.FakeShaArg) -and -not ($r1.Calls | Where-Object { $_ -like "release upload*" })
    $r2Ok = ($r2.ExitCode -eq 0) -and ($null -ne $r2Upload) -and (@($r2Upload.args) -contains $r2.FakeExeArg) -and (@($r2Upload.args) -contains $r2.FakeShaArg) -and ($r2.Calls | Where-Object { $_ -like "release edit*" }) -and -not ($r2.Calls | Where-Object { $_ -like "release create*" })
    Assert-Case -Name "retry_flow" -Condition ($r1Ok -and $r2Ok) -Detail "r1=$($r1.ExitCode) [$($r1.Calls -join ' | ')] r2=$($r2.ExitCode) [$($r2.Calls -join ' | ')]"
} finally {
    if (Test-Path -LiteralPath $tmpRoot) {
        Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if ($failures.Count -gt 0) {
    Write-Error "Stubbed gh workflow tests failed: $($failures -join '; ')"
    exit 1
}
Write-Host "ALL STUBBED GH WORKFLOW TESTS PASSED."
exit 0
