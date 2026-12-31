[CmdletBinding()]
param(
    [string]$CloudUrl,
    [string]$Username,
    [SecureString]$Password
)

# 在 Windows PowerShell 5.1 / PowerShell 7 上运行：用管理员会话轮换云端 DM 同步令牌，
# 只把新令牌写入当前用户的环境变量，不输出、不落盘明文令牌。

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

function Resolve-CloudBaseUrl {
    param([string]$ExplicitUrl)

    $candidate = $ExplicitUrl
    if ([string]::IsNullOrWhiteSpace($candidate)) {
        $candidate = $env:DM_CLOUD_BASE_URL
    }
    if ([string]::IsNullOrWhiteSpace($candidate)) {
        $schedulerConfig = Join-Path $PSScriptRoot 'scheduler.json'
        if (Test-Path -LiteralPath $schedulerConfig) {
            try {
                $cfg = Get-Content -LiteralPath $schedulerConfig -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($cfg -and $cfg.cloud_base_url) {
                    $candidate = [string]$cfg.cloud_base_url
                }
            } catch {
                # 地址解析失败时在下方统一提示
            }
        }
    }
    if ([string]::IsNullOrWhiteSpace($candidate)) {
        throw '未找到云端地址：请设置环境变量 DM_CLOUD_BASE_URL，或用 -CloudUrl 指定地址。'
    }
    $candidate = $candidate.Trim().TrimEnd('/')
    if ($candidate -notmatch '^https?://') {
        throw '云端地址必须以 http:// 或 https:// 开头。'
    }
    return $candidate
}

function Get-ApiErrorMessage {
    param($RecordedError)

    $bodies = @()
    $details = $null
    if ($RecordedError.PSObject.Properties['ErrorDetails']) {
        $details = $RecordedError.ErrorDetails
    }
    if ($details -and $details.PSObject.Properties['Message'] -and $details.Message) {
        $bodies += [string]$details.Message
    }
    $exception = $null
    if ($RecordedError.PSObject.Properties['Exception']) {
        $exception = $RecordedError.Exception
    }
    $response = $null
    if ($exception -and $exception.PSObject.Properties['Response']) {
        $response = $exception.Response
    }
    if ($response) {
        try {
            $stream = $response.GetResponseStream()
            if ($stream) {
                $reader = New-Object System.IO.StreamReader($stream)
                try {
                    $bodies += $reader.ReadToEnd()
                } finally {
                    $reader.Dispose()
                }
            }
        } catch {
            # 读取不到响应正文时退回异常消息
        }
    }
    foreach ($raw in $bodies) {
        if ([string]::IsNullOrWhiteSpace($raw)) { continue }
        try {
            $parsed = $raw | ConvertFrom-Json
            if ($parsed -and $parsed.error) {
                return [string]$parsed.error
            }
        } catch {
            # 不是 JSON，直接显示正文
        }
        return $raw.Trim()
    }
    if ($exception -and $exception.PSObject.Properties['Message'] -and $exception.Message) {
        return [string]$exception.Message
    }
    return '未知错误'
}

$baseUrl = $null
$session = $null
$loggedIn = $false
$plainPassword = $null
$loginBody = $null
$rotateResult = $null
$newToken = $null
$rotated = $false
$failed = $false

try {
    $baseUrl = Resolve-CloudBaseUrl -ExplicitUrl $CloudUrl

    if ([string]::IsNullOrWhiteSpace($Username)) {
        $Username = Read-Host '请输入云端管理员用户名'
    }
    $Username = $Username.Trim()
    if ([string]::IsNullOrWhiteSpace($Username)) {
        throw '用户名不能为空。'
    }
    if (-not $Password) {
        $Password = Read-Host '请输入云端管理员密码（输入不回显）' -AsSecureString
    }
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Password)
    try {
        $plainPassword = [Runtime.InteropServices.Marshal]::PtrToStringUni($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
    if ([string]::IsNullOrEmpty($plainPassword)) {
        throw '密码不能为空。'
    }

    $loginBody = @{ username = $Username; password = $plainPassword } | ConvertTo-Json -Compress
    $loginResult = Invoke-RestMethod -Uri ($baseUrl + '/api/login') -Method Post `
        -ContentType 'application/json; charset=utf-8' `
        -Body ([Text.Encoding]::UTF8.GetBytes($loginBody)) `
        -SessionVariable session -TimeoutSec 30
    $loggedIn = $true
    $mustChange = $false
    if ($loginResult -and $loginResult.PSObject.Properties['must_change_pwd']) {
        $mustChange = [bool]$loginResult.must_change_pwd
    }
    if (-not $mustChange -and $loginResult -and $loginResult.user -and
        $loginResult.user.PSObject.Properties['must_change_pwd']) {
        $mustChange = [bool]$loginResult.user.must_change_pwd
    }
    if ($mustChange) {
        throw '该管理员账号仍使用初始/临时密码，请先在后台修改密码后再轮换令牌。'
    }

    $writeHeaders = @{ 'X-Dashboard-Client' = '1' }
    $rotateResult = Invoke-RestMethod -Uri ($baseUrl + '/api/dm-sync/token/rotate') -Method Post `
        -WebSession $session -Headers $writeHeaders -ContentType 'application/json' -Body '{}' -TimeoutSec 30
    if (-not $rotateResult -or -not $rotateResult.PSObject.Properties['token']) {
        throw '云端返回中没有新令牌，未修改本机环境变量。'
    }
    $newToken = [string]$rotateResult.token
    if ([string]::IsNullOrWhiteSpace($newToken)) {
        throw '云端返回了空令牌，未修改本机环境变量。'
    }

    $rotated = $true
    [Environment]::SetEnvironmentVariable('DM_SYNC_TOKEN', $newToken, 'User')
    Write-Host '令牌轮换成功，已写入当前用户环境变量 DM_SYNC_TOKEN。' -ForegroundColor Green
    Write-Host '旧全局令牌已立即失效：仍使用全局令牌的 legacy 任务及在途周期会认证失败，请先停用并等其结束。'
    Write-Host '已注册执行节点使用自己的节点凭据，不受本次全局令牌轮换影响，无需重启计划任务。'
    Write-Host '已打开的 PowerShell 窗口不会自动刷新；请新开窗口，或执行：'
    Write-Host '  $env:DM_SYNC_TOKEN = [Environment]::GetEnvironmentVariable("DM_SYNC_TOKEN", "User")'
} catch {
    $failed = $true
    $reason = Get-ApiErrorMessage $_
    if ($rotated) {
        Write-Host ('云端令牌已轮换，但本机环境变量保存失败：' + $reason) -ForegroundColor Red
        Write-Host '旧全局令牌已立即失效；请修复当前用户环境变量写入权限后重新运行本脚本，再轮换一次。' -ForegroundColor Yellow
    } else {
        Write-Host ('令牌轮换失败：' + $reason) -ForegroundColor Red
    }
} finally {
    if ($loggedIn -and $session -and $baseUrl) {
        try {
            Invoke-RestMethod -Uri ($baseUrl + '/api/logout') -Method Post `
                -WebSession $session -Headers @{ 'X-Dashboard-Client' = '1' } `
                -ContentType 'application/json' -Body '{}' -TimeoutSec 10 | Out-Null
        } catch {
            Write-Warning '云端会话注销失败；该会话会按服务端过期时间自动失效。'
        }
    }
    $plainPassword = $null
    $loginBody = $null
    $newToken = $null
    $rotateResult = $null
    $Password = $null
}

if ($failed) {
    exit 1
}
