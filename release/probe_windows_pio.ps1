$ErrorActionPreference = 'Stop'
$Sandbox = Join-Path $env:RUNNER_TEMP ("pio-probe-" + [guid]::NewGuid())
$Zip = Join-Path $Sandbox 'public-baseline-components.zip'
$Moved = Join-Path $Sandbox '搬移 工具链'
$Group = "Public baseline PlatformIO $([guid]::NewGuid())"
$OldPath = $env:Path
$Python = (Get-Command python).Source
$Script = Join-Path $PSScriptRoot 'probe_windows_pio.py'
New-Item -ItemType Directory -Path $Sandbox | Out-Null
& $Python $Script --stage $Zip
if ($LASTEXITCODE -ne 0) { throw 'Public-baseline preload or online build failed' }
[System.IO.Compression.ZipFile]::ExtractToDirectory($Zip, $Moved)

try {
    if (Get-NetFirewallProfile -PolicyStore ActiveStore | Where-Object { -not $_.Enabled }) {
        throw 'Windows firewall profile disabled'
    }
    $Executables = @(Get-ChildItem -LiteralPath $Moved -File -Recurse -Filter '*.exe')
    if (-not $Executables) { throw 'The baseline archive contains no Windows executables' }
    foreach ($Exe in $Executables) {
        New-NetFirewallRule -DisplayName "$Group $($Exe.Name)" -Group $Group -Direction Outbound `
            -Program $Exe.FullName -Action Block -Profile Any | Out-Null
    }
    if (@(Get-NetFirewallRule -Group $Group -PolicyStore ActiveStore).Count -ne $Executables.Count) {
        throw 'Could not confirm outbound rules on the relocated compiler and runtime'
    }
    $env:Path = "$env:SystemRoot\System32;$env:SystemRoot"
    & $Python $Script --compile-moved $Moved
    if ($LASTEXITCODE -ne 0) { throw 'Relocated public-baseline offline build failed' }
} finally {
    Get-NetFirewallRule -Group $Group -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    $env:Path = $OldPath
}
