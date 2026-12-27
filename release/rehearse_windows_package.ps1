$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:GITHUB_EVENT_NAME -notin @('pull_request', 'push')) {
    throw 'Internal Windows rehearsal requires a CI runner'
}
$Scratch = Join-Path $env:RUNNER_TEMP ("console-pair-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -Type Directory -Path $Scratch | Out-Null
$GuiRequirements = Join-Path $PSScriptRoot 'windows-gui-requirements.txt'
python -m pip --isolated install --index-url https://pypi.org/simple --require-hashes '--only-binary=:all:' -r $GuiRequirements
if ($LASTEXITCODE -ne 0) { throw 'Could not prepare pinned Windows GUI packaging dependencies' }
$MissingLauncher = Join-Path $Scratch 'launcher-missing-runtime.exe'
python (Join-Path $PSScriptRoot 'build_windows.py') --output $Scratch --test-only --missing-launcher $MissingLauncher
if ($LASTEXITCODE -ne 0) { throw 'Internal candidate assembly did not complete' }
$Test = @{
    Zip = (Join-Path $Scratch 'MugglesWand-Console-windows-x64.zip')
    Training = (Join-Path $Scratch 'MugglesWand-Training-windows-x64.zip')
    Receipt = (Join-Path $Scratch 'verified-windows.json')
    MissingLauncher = $MissingLauncher
}
& (Join-Path $PSScriptRoot 'test_windows_zip.ps1') @Test
