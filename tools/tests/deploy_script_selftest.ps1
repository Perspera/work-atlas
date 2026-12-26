# Offline self-test for deploy/deploy.ps1. It never calls npm/scp/ssh for real:
# external commands are replaced by test functions, and nothing is sent to a server.

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$script = Join-Path $repo 'deploy\deploy.ps1'
$oldTemp = $env:TEMP
$fakeTemp = Join-Path ([System.IO.Path]::GetTempPath()) ('wa-deploy-selftest-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $fakeTemp -Force | Out-Null

function global:npm { $global:npmCalls++; $global:LASTEXITCODE = $global:NpmExit }
function global:tar {
    $global:tarCalls++
    $global:TarArgs = @($args)
    $i = -1
    for ($j = 0; $j -lt $args.Count; $j++) { if ([string]$args[$j] -eq '-czf') { $i = $j; break } }
    if ($i -ge 0 -and ($i + 1) -lt $args.Count) {
        [System.IO.File]::WriteAllText([string]$args[$i + 1], 'fake-tar')
    }
    $global:LASTEXITCODE = 0
}
function global:scp {
    $global:scpCalls++
    foreach ($a in $args) {
        if ($a -is [string] -and (Test-Path -LiteralPath $a) -and $a -match '\.sh$') {
            Copy-Item -LiteralPath $a -Destination $global:CapturedSh -Force
        }
    }
    $global:LASTEXITCODE = 0
}
function global:ssh {
    $global:sshCalls++
    $global:LastSshArg = [string]$args[$args.Count - 1]
    $global:LASTEXITCODE = $global:SshExit
}

function Reset-Counters {
    $global:npmCalls = 0; $global:tarCalls = 0; $global:scpCalls = 0; $global:sshCalls = 0
    $global:LastSshArg = ''; $global:CapturedSh = ''; $global:TarArgs = @()
}

try {
    $env:TEMP = $fakeTemp
    $global:NpmExit = 0

    # 1. Success path: the remote script is rendered and shipped, and external
    #    commands are only test doubles. Verify timeout/keep placeholders and syntax.
    Reset-Counters
    $global:SshExit = 0
    $global:CapturedSh = Join-Path $fakeTemp 'captured-remote.sh'
    & $script -HealthTimeoutSeconds 17 -Keep 3 6>$null
    if ($global:sshCalls -ne 1 -or $global:scpCalls -ne 2) { throw 'unexpected npm/scp/ssh call counts' }
    foreach ($excluded in @('./.tmp', './.venv', './dm_incremental_flow_*', './m3_archive_test_*', './wa-release-*.sh')) {
        if (-not ($global:TarArgs -contains "--exclude=$excluded")) { throw "deploy tar does not exclude: $excluded" }
    }
    if (-not (Test-Path -LiteralPath $global:CapturedSh)) { throw 'remote shell script was not captured' }
    $remoteText = [System.IO.File]::ReadAllText($global:CapturedSh, [System.Text.Encoding]::UTF8)
    foreach ($needle in @('WAIT=17', 'KEEP=3', 'for i in $(seq 1 "$WAIT"); do', 'RESTORED=0', '已回滚，旧版本健康检查通过')) {
        if (-not $remoteText.Contains($needle)) { throw "rendered remote script missing: $needle" }
    }
    if ([string]::IsNullOrEmpty($global:LastSshArg)) { throw 'ssh command was not captured' }
    if (-not $global:LastSshArg.Contains('rc=$?; rm -f')) { throw 'ssh wrapper does not capture remote exit code' }

    # 2. Bash syntax check + real exit-code propagation through the same wrapper.
    $bash = @('D:\Git\bin\bash.exe', 'D:\Git\usr\bin\bash.exe') | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if ($bash) {
        & $bash -n $global:CapturedSh
        if ($LASTEXITCODE -ne 0) { throw 'rendered remote bash script failed bash -n' }

        $probe = Join-Path $fakeTemp 'probe-fail.sh'
        [System.IO.File]::WriteAllText($probe, "exit 7`n", (New-Object System.Text.ASCIIEncoding))
        $probePosix = '/' + ($probe.Substring(0, 1).ToLower()) + ($probe.Substring(2) -replace '\\', '/')
        $wrapper = "bash '$probePosix'; rc=`$?; rm -f '$probePosix'; exit `$rc"
        & $bash -c $wrapper
        if ($LASTEXITCODE -ne 7) { throw "bash wrapper lost exit code: got $LASTEXITCODE" }
        if (Test-Path -LiteralPath $probe) { throw 'bash wrapper did not remove temp script' }
    }

    # 3. Failure path: ssh reports the real remote failure (1), deploy.ps1 must
    #    surface it as an exception instead of printing success.
    Reset-Counters
    $global:SshExit = 1
    $global:NpmExit = 0
    $thrown = $false
    try {
        & $script -HealthTimeoutSeconds 17 6>$null
    } catch {
        $thrown = $true
        if ($_.Exception.Message -notmatch '发布失败（退出码 1）') { throw "unexpected failure message: $($_.Exception.Message)" }
    }
    if (-not $thrown) { throw 'failure path did not throw' }

    Write-Host 'DEPLOY_SELFTEST PASSED'
} finally {
    $env:TEMP = $oldTemp
    Remove-Item -LiteralPath $fakeTemp -Recurse -Force -ErrorAction SilentlyContinue
}
