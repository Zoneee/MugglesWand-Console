$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:GITHUB_EVENT_NAME -ne 'pull_request') {
    throw 'Internal Windows rehearsal is restricted to a GitHub pull request runner'
}
$Scratch = Join-Path $env:RUNNER_TEMP ("console-rehearsal-" + [guid]::NewGuid())
New-Item -Type Directory -Path $Scratch | Out-Null
$VsWhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$Instances = @((& $VsWhere -products '*' -format json) | ConvertFrom-Json)
if ($LASTEXITCODE -ne 0) { throw 'Could not inspect the runner Visual Studio installations' }
$Names = 'vcruntime140.dll', 'vcruntime140_1.dll', 'msvcp140.dll', 'msvcp140_1.dll', 'msvcp140_2.dll'
$OptionsFound = @(foreach ($Instance in $Instances) {
    if (-not $Instance.isComplete -or $Instance.isPrerelease) { continue }
    $Pattern = Join-Path $Instance.installationPath 'VC\Redist\MSVC\*\x64\Microsoft.VC*.CRT'
    foreach ($Path in Get-ChildItem -Path $Pattern -Directory) {
        if (@($Names | Where-Object { -not (Test-Path -LiteralPath (Join-Path $Path.FullName $_) -PathType Leaf) }).Count) {
            continue
        }
        [pscustomobject]@{
            Path = $Path
            Instance = $Instance
            Version = [version]$Path.Parent.Parent.Name
        }
    }
})
$Selection = $OptionsFound | Sort-Object -Property Version -Descending | Select-Object -First 1
if ($null -eq $Selection) { throw 'No complete stable Visual Studio x64 CRT REDIST directory was found' }
$Evidence = @{
    path = $Selection.Path.FullName
    product = $Selection.Instance.productId
    display_name = $Selection.Instance.displayName
    installation_version = $Selection.Instance.installationVersion
    channel = $Selection.Instance.channelId
    relative_directory = [System.IO.Path]::GetRelativePath($Selection.Instance.installationPath, $Selection.Path.FullName)
    files = @{}
}
foreach ($Name in $Names) {
    $Path = Join-Path $Selection.Path.FullName $Name
    $Signature = Get-AuthenticodeSignature -LiteralPath $Path
    $File = Get-Item -LiteralPath $Path
    $Evidence.files[$Name] = @{
        version = $File.VersionInfo.FileVersion
        sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
        signature = [string]$Signature.Status
        publisher = $Signature.SignerCertificate.Subject
    }
}
$RuntimeProbe = Join-Path $Scratch 'runner-runtime.json'
$Evidence | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8NoBOM -LiteralPath $RuntimeProbe
Write-Host ("runner_redist=" + ($Evidence | ConvertTo-Json -Depth 6 -Compress))
foreach ($Name in $Names) {
    $Entry = $Evidence.files[$Name]
    if ($Entry.signature -ne 'Valid' -or $Entry.publisher -notmatch 'O=Microsoft Corporation') {
        throw "Runner REDIST signature could not be verified for $Name"
    }
}
$GuiRequirements = Join-Path $PSScriptRoot 'windows-gui-requirements.txt'
python -m pip --isolated install --index-url https://pypi.org/simple --require-hashes '--only-binary=:all:' -r $GuiRequirements
if ($LASTEXITCODE -ne 0) { throw 'Could not prepare pinned Windows GUI packaging dependencies' }
python (Join-Path $PSScriptRoot 'rehearse_windows_package.py') $Scratch $RuntimeProbe
if ($LASTEXITCODE -ne 0) { throw 'Internal candidate ZIP assembly did not complete' }
$Receipt = Join-Path $Scratch 'internal-verified-windows.json'
& (Join-Path $PSScriptRoot 'test_windows_zip.ps1') -Zip (Join-Path $Scratch 'Console-internal-rehearsal.zip') -Receipt $Receipt -RuntimeProbe $RuntimeProbe
Write-Host ("internal_smoke=" + (Get-Content -Raw -Encoding UTF8 -LiteralPath $Receipt | ConvertFrom-Json | ConvertTo-Json -Compress))
