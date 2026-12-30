param(
    [Parameter(Mandatory = $true)][string] $Zip,
    [Parameter(Mandatory = $true)][string] $Training,
    [Parameter(Mandatory = $true)][string] $Receipt,
    [Parameter(Mandatory = $true)][string] $MissingLauncher
)
$ErrorActionPreference = 'Stop'
$Zip = (Resolve-Path -LiteralPath $Zip).Path
$Training = (Resolve-Path -LiteralPath $Training).Path
$Receipt = [System.IO.Path]::GetFullPath($Receipt)
$MissingLauncher = (Resolve-Path -LiteralPath $MissingLauncher).Path
$Python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$PowerShell = (Get-Process -Id $PID).Path
$Browser = @(
    (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe')
    (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe')
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $Browser) { throw 'Chrome or Edge is required to open the bundled guide' }
$Sandbox = Join-Path $env:RUNNER_TEMP ('离线验收 路径 ' + [guid]::NewGuid().ToString('N').Substring(0, 8))
$Bundle = Join-Path $Sandbox '应用 program'
$Group = "Console ZIP test $([guid]::NewGuid())"
$OldPath = $env:Path
$OldLocal = $env:LOCALAPPDATA
$OldUser = $env:USERPROFILE
try {
    [System.IO.Compression.ZipFile]::ExtractToDirectory($Zip, $Bundle)
    $env:LOCALAPPDATA = Join-Path $Sandbox '个人 数据'
    $env:USERPROFILE = Join-Path $Sandbox '空白 用户'
    New-Item -ItemType Directory -Path $env:LOCALAPPDATA, $env:USERPROFILE | Out-Null
    $env:Path = "$env:SystemRoot\System32;$env:SystemRoot"
    $Profiles = Get-NetFirewallProfile -PolicyStore ActiveStore
    if ($Profiles | Where-Object { -not $_.Enabled }) { throw 'Windows firewall profile disabled' }
    $Asset = Get-Content -Raw -LiteralPath (Join-Path $Bundle 'training-component.json') | ConvertFrom-Json
    $Trainer = Join-Path $env:LOCALAPPDATA "MugglesWand\training\$($Asset.sha256)\python\python.exe"
    $Programs = @(Get-ChildItem -LiteralPath $Bundle -Recurse -File -Filter '*.exe' | ForEach-Object FullName)
    $Programs += @($Trainer, $MissingLauncher, $Browser)
    foreach ($Program in $Programs) {
        New-NetFirewallRule -DisplayName "$Group $([IO.Path]::GetFileName($Program))" -Group $Group -Direction Outbound -Program $Program -Action Block -Profile Any -RemoteAddress Internet | Out-Null
    }
    $Rules = @(Get-NetFirewallRule -Group $Group -PolicyStore ActiveStore)
    if ($Rules.Count -ne $Programs.Count -or ($Rules | Where-Object {
        $_.Enabled -ne 'True' -or $_.Action -ne 'Block' -or $_.Direction -ne 'Outbound'
    })) {
        throw 'Unable to verify the candidate firewall rules'
    }
    Write-Host "outbound_block_rules=$($Rules.Count); scope=Internet; local_release=127.0.0.1; isolated_windows_zip=$Bundle"
    $SmokeResult = Join-Path $Sandbox 'smoke.json'
    & $Python -X utf8 (Join-Path $PSScriptRoot 'smoke_windows.py') $Bundle $Training $MissingLauncher $PowerShell $SmokeResult $Browser
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $SmokeResult)) {
        throw 'The Windows candidate pair did not pass its acceptance'
    }
    $Result = Get-Content -Raw -Encoding UTF8 -LiteralPath $SmokeResult | ConvertFrom-Json -AsHashtable
    $Manifest = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $Bundle 'BUNDLE.json') | ConvertFrom-Json
    if ($env:MUGGLESWAND_ALPHA_RECEIPT) {
        $Alpha = Get-Content -Raw -Encoding UTF8 -LiteralPath $env:MUGGLESWAND_ALPHA_RECEIPT | ConvertFrom-Json
        if ($Alpha.status -ne 'passed' -or $Alpha.simulation.status -ne 'passed' -or
            $Alpha.simulation.external_attempts -ne 0 -or $Alpha.console_build.commit -ne $Manifest.console_commit -or
            $Alpha.package_fingerprint -ne $Manifest.package_fingerprint) {
            throw 'The simulator receipt does not match the accepted Windows build'
        }
        $Hang = $Alpha.simulation.automatic_hang
        if ($Hang.build -ne $Manifest.console_build.build_id -or
            $Hang.no_f8_wait -ne 'passed' -or $Hang.f8_before -ne 'passed' -or
            $Hang.f8_in_dialog -ne 'passed' -or $Hang.switch_focus -ne 'passed' -or
            $Hang.blocked_before_input -ne 'passed' -or $Hang.tk_frames -lt 1 -or
            $Hang.heartbeat_age_ms -lt 3000) {
            throw 'Missing native Windows automatic hang evidence for the accepted build'
        }
    }
    $Result.console_commit = $Manifest.console_commit
    $Result.package_fingerprint = $Manifest.package_fingerprint
    $Result.package_layout = $Manifest.layout
    $Result.windows_file_versions = @{}
    foreach ($Name in @('MugglesWand-Console.exe', 'program/MugglesWand-Console.exe')) {
        $Properties = (Get-Item -LiteralPath (Join-Path $Bundle $Name)).VersionInfo
        $Result.windows_file_versions[$Name] = @{
            product_version = $Properties.ProductVersion
            file_version = $Properties.FileVersion
            numeric_version = @($Properties.FileMajorPart, $Properties.FileMinorPart,
                $Properties.FileBuildPart, $Properties.FilePrivatePart)
            prerelease = $Properties.IsPreRelease
        }
    }
    $Result.assets = @{}
    foreach ($Item in @($Zip, $Training)) {
        $Result.assets[[IO.Path]::GetFileName($Item)] = @{
            bytes = (Get-Item -LiteralPath $Item).Length
            sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $Item).Hash.ToLowerInvariant()
        }
    }
    $Result | ConvertTo-Json -Depth 8 | Set-Content -Encoding utf8NoBOM -LiteralPath $Receipt
    Write-Host ('windows_acceptance=' + ($Result | ConvertTo-Json -Depth 8 -Compress))
} finally {
    Get-NetFirewallRule -Group $Group -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    $env:Path = $OldPath
    $env:LOCALAPPDATA = $OldLocal
    $env:USERPROFILE = $OldUser
}
