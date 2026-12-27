$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$Sandbox = Join-Path $env:RUNNER_TEMP ("pio-probe-" + [guid]::NewGuid())
$Zip = Join-Path $Sandbox 'public-candidate-components.zip'
$Moved = Join-Path $Sandbox '搬移 工具链'
$TrainingSite = Join-Path $Sandbox 'training-site'
$Group = "Public candidate PlatformIO $([guid]::NewGuid())"
$OldPath = $env:Path
$Python = (Get-Command python).Source
$Script = Join-Path $PSScriptRoot 'probe_windows_pio.py'
New-Item -ItemType Directory -Path $Sandbox | Out-Null
& $Python $Script --stage $Zip
if ($LASTEXITCODE -ne 0) { throw 'Public firmware candidate preload failed' }
[System.IO.Compression.ZipFile]::ExtractToDirectory($Zip, $Moved)

# The runner's training interpreter stays outside the relocated component ZIP.
& $Python -m pip --isolated install --index-url https://pypi.org/simple --no-compile --require-hashes `
    '--only-binary=:all:' --target $TrainingSite -r (Join-Path $PSScriptRoot 'windows-requirements.txt')
$TrainingReady = $LASTEXITCODE -eq 0
if (-not $TrainingReady) { Write-Warning 'Locked Windows CPU dependencies did not install' }

try {
    if (Get-NetFirewallProfile -PolicyStore ActiveStore | Where-Object { -not $_.Enabled }) {
        throw 'Windows firewall profile disabled'
    }
    $Executables = @(Get-ChildItem -LiteralPath $Moved -File -Recurse -Filter '*.exe')
    if (-not $Executables) { throw 'The candidate archive contains no Windows executables' }
    $Programs = @($Executables | ForEach-Object FullName)
    $Toolchain = Join-Path $Moved 'platformio'
    $BuildTools = Join-Path $Moved 'synthetic-build\platformio'
    $Programs += @(Get-ChildItem -LiteralPath $Toolchain -File -Recurse -Filter '*.exe' | ForEach-Object {
        Join-Path $BuildTools ([System.IO.Path]::GetRelativePath($Toolchain, $_.FullName))
    })
    $Programs += $Python
    $Programs = @($Programs | Sort-Object -Unique)
    foreach ($Program in $Programs) {
        New-NetFirewallRule -DisplayName "$Group $([System.IO.Path]::GetFileName($Program))" -Group $Group `
            -Direction Outbound -Program $Program -Action Block -Profile Any | Out-Null
    }
    $Rules = @(Get-NetFirewallRule -Group $Group -PolicyStore ActiveStore)
    $Invalid = @($Rules | Where-Object { $_.Enabled -ne 'True' -or $_.Action -ne 'Block' -or $_.Direction -ne 'Outbound' })
    if ($Rules.Count -ne $Programs.Count -or $Invalid.Count) {
        throw 'Could not confirm active outbound block rules on the relocated compiler and test interpreters'
    }
    Write-Host "outbound_block_rules=$($Rules.Count); candidate_checkout=$Moved"
    $env:Path = "$env:SystemRoot\System32;$env:SystemRoot"
    & $Python $Script --compile-moved $Moved
    $PublicCompile = $LASTEXITCODE
    $SyntheticCompile = 1
    if ($TrainingReady) {
        & $Python $Script --compile-synthetic $Moved --training-site $TrainingSite
        $SyntheticCompile = $LASTEXITCODE
    }
    if ($PublicCompile -ne 0 -or $SyntheticCompile -ne 0) {
        throw "Offline candidate evidence incomplete. Public compile=$PublicCompile; synthetic-model compile=$SyntheticCompile"
    }
} finally {
    Get-NetFirewallRule -Group $Group -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    $env:Path = $OldPath
}
