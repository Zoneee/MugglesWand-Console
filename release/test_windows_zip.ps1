param(
    [Parameter(Mandatory = $true)][string] $Zip,
    [Parameter(Mandatory = $true)][string] $Receipt,
    [string] $RuntimeProbe
)
$ErrorActionPreference = 'Stop'
$Zip = (Resolve-Path $Zip).Path
$Receipt = [System.IO.Path]::GetFullPath($Receipt)
if ((Get-Item $Zip).Length -ge 2147483648) { throw 'Windows ZIP must be smaller than 2 GiB' }
$Sandbox = Join-Path $env:RUNNER_TEMP ("离线验收 路径 " + [guid]::NewGuid())
$Bundle = Join-Path $Sandbox '应用 program'
$Group = "Console ZIP test $([guid]::NewGuid())"
$Gui = $null
$OldPath = $env:Path
$OldLocal = $env:LOCALAPPDATA
$OldUser = $env:USERPROFILE
try {
    New-Item -ItemType Directory -Path $Sandbox | Out-Null
    [System.IO.Compression.ZipFile]::ExtractToDirectory($Zip, $Bundle)
    $env:LOCALAPPDATA = Join-Path $Sandbox '个人 数据'
    $env:USERPROFILE = Join-Path $Sandbox '空白 用户'
    New-Item -ItemType Directory -Path $env:LOCALAPPDATA, $env:USERPROFILE | Out-Null
    # Keep system Windows tools available. Exclude runner-installed Python, Git and pio.
    $env:Path = "$env:SystemRoot\System32;$env:SystemRoot"
    $Profiles = Get-NetFirewallProfile -PolicyStore ActiveStore
    if ($Profiles | Where-Object { -not $_.Enabled }) { throw 'Windows firewall profile disabled' }
    $Executables = @(Get-ChildItem -LiteralPath $Bundle -Recurse -File -Filter '*.exe')
    if ($Executables.Count -eq 0) { throw 'ZIP did not contain any executables' }
    $Programs = @($Executables | ForEach-Object FullName)
    foreach ($Program in $Programs) {
        # Windows expands the Internet keyword for both address families.
        # The test interpreter separately permits only the numeric loopback peer.
        $Scope = if ($Program -eq (Join-Path $Bundle 'python\python.exe')) { 'Internet' } else { 'Any' }
        New-NetFirewallRule -DisplayName "$Group $([System.IO.Path]::GetFileName($Program))" -Group $Group `
            -Direction Outbound -Program $Program -Action Block -Profile Any -RemoteAddress $Scope | Out-Null
    }
    $Rules = @(Get-NetFirewallRule -Group $Group -PolicyStore ActiveStore)
    if ($Rules.Count -ne $Programs.Count -or ($Rules | Where-Object {
        $_.Enabled -ne 'True' -or $_.Action -ne 'Block' -or $_.Direction -ne 'Outbound'
    })) {
        throw 'Unable to verify all ZIP executables are blocked by the local firewall'
    }
    Write-Host "outbound_block_rules=$($Rules.Count); training_scope=Internet; other_executables=Any; isolated_windows_zip=$Bundle"
    # Isolate the application data and PATH. Run executables directly from the ZIP extraction.
    # A loopback peer exercises the model protocol in the isolated ZIP smoke.
    $Gui = Start-Process -FilePath (Join-Path $Bundle 'MugglesWand-Console.exe') -WorkingDirectory $Bundle -PassThru
    $Deadline = (Get-Date).AddSeconds(40)
    do {
        Start-Sleep -Milliseconds 250
        $Gui.Refresh()
        if ($Gui.HasExited) { throw "Console exited before opening a window ($($Gui.ExitCode))" }
    } until ($Gui.MainWindowHandle -ne 0 -or (Get-Date) -gt $Deadline)
    if ($Gui.MainWindowHandle -eq 0 -or $Gui.MainWindowTitle -notmatch '4\.4\.1|魔杖控制中心') {
        throw 'No Console main window was observed'
    }
    Write-Host "extracted_console_window=$($Gui.MainWindowTitle)"
    if (-not $Gui.CloseMainWindow() -or -not $Gui.WaitForExit(10000)) {
        throw 'Console did not close normally'
    }
    $SmokeResult = Join-Path $Sandbox 'smoke.json'
    $Python = Join-Path $Bundle 'python\python.exe'
    if ($RuntimeProbe) {
        & $Python -X utf8 (Join-Path $PSScriptRoot 'verify_app_local_msvc.py') $RuntimeProbe
        if ($LASTEXITCODE -ne 0) { throw 'Extracted app-local Visual C++ runtime did not validate' }
    }
    & $Python -X utf8 (Join-Path $PSScriptRoot 'smoke_windows.py') $Bundle $SmokeResult
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $SmokeResult)) {
        throw 'Offline training or model-install protocol simulation failed'
    }
    $Result = Get-Content -Raw -Encoding UTF8 $SmokeResult | ConvertFrom-Json
    if ($Result.offline_training -ne 'passed' -or $Result.model_protocol -ne 'passed' -or -not $Result.synthetic_samples) {
        throw 'Offline smoke completion receipt missing'
    }
    $Manifest = Get-Content -Raw -Encoding UTF8 (Join-Path $Bundle 'BUNDLE.json') | ConvertFrom-Json
    @{
        console_commit = $Manifest.console_commit
        package_fingerprint = $Manifest.package_fingerprint
        package_layout = $Manifest.layout
        zip_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $Zip).Hash.ToLowerInvariant()
        bytes = (Get-Item $Zip).Length
        gui = 'passed'
        offline_training = 'passed'
        model_protocol = 'passed'
        protocol_evidence = $Result.protocol_evidence
        model_bundle_sha256 = $Result.model_bundle_sha256
    } | ConvertTo-Json | Set-Content -Encoding utf8NoBOM -LiteralPath $Receipt
} finally {
    if ($null -ne $Gui -and -not $Gui.HasExited) { Stop-Process -Id $Gui.Id -Force }
    Get-NetFirewallRule -Group $Group -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    $env:Path = $OldPath
    $env:LOCALAPPDATA = $OldLocal
    $env:USERPROFILE = $OldUser
}
