# Internal provenance and app-local load test. The installer and DLLs are never uploaded.
$ErrorActionPreference = 'Stop'
$Root = Join-Path $env:RUNNER_TEMP ("msvc-probe-" + [guid]::NewGuid())
$EvidencePath = Join-Path $PSScriptRoot 'windows-msvc-probe.json'
$Evidence = Get-Content -Raw -LiteralPath $EvidencePath | ConvertFrom-Json
$PythonInput = (Get-Content -Raw (Join-Path $PSScriptRoot 'windows-inputs.json') | ConvertFrom-Json).python
$App = Join-Path $Root 'app-local'
$Attached = Join-Path $Root 'attached'
$Files = Join-Path $Root 'files'
New-Item -ItemType Directory -Path $App, $Attached, $Files | Out-Null
$Installer = Join-Path $Root 'VC_redist.x64.exe'
Invoke-WebRequest -Uri $Evidence.installer -OutFile $Installer
if ((Get-FileHash -LiteralPath $Installer).Hash -ne $Evidence.sha256) { throw 'Unexpected Microsoft installer bytes' }
$Signature = Get-AuthenticodeSignature -LiteralPath $Installer
if ($Signature.Status -ne 'Valid' -or $Signature.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') {
    throw 'Expected a valid Microsoft Authenticode signature'
}
Write-Host "Microsoft installer verified: $($Evidence.version) $($Evidence.sha256)"
$Payload = Join-Path $Root 'attached.cab'
$Bytes = [System.IO.File]::ReadAllBytes($Installer)
$Stream = [System.IO.File]::OpenWrite($Payload)
try {
    $Stream.Write($Bytes, $Evidence.attached_cab_offset, $Evidence.attached_cab_bytes)
} finally {
    $Stream.Dispose()
}
& expand.exe '-F:*' $Payload $Attached
if ($LASTEXITCODE -ne 0) { throw 'Could not extract the pinned installer cabinet' }
$Minimum = Join-Path $Root 'minimum-x64.cab'
Copy-Item -LiteralPath (Join-Path $Attached $Evidence.amd64_minimum_cab) -Destination $Minimum
& expand.exe '-F:*' $Minimum $Files
if ($LASTEXITCODE -ne 0) { throw 'Could not extract the pinned amd64 runtime cabinet' }
$PythonArchive = Join-Path $Root 'python.zip'
Invoke-WebRequest -Uri $PythonInput.url -OutFile $PythonArchive
if ((Get-FileHash -LiteralPath $PythonArchive).Hash -ne $PythonInput.sha256) { throw 'Unexpected embedded Python bytes' }
[System.IO.Compression.ZipFile]::ExtractToDirectory($PythonArchive, $App, $true)
foreach ($Dll in $Evidence.files.PSObject.Properties) {
    $Source = Join-Path $Files "$($Dll.Name)_amd64"
    if ((Get-FileHash -LiteralPath $Source).Hash -ne $Dll.Value) { throw "Wrong runtime digest: $($Dll.Name)" }
    $Version = (Get-Item -LiteralPath $Source).VersionInfo
    $FileVersion = "$($Version.FileMajorPart).$($Version.FileMinorPart).$($Version.FileBuildPart).$($Version.FilePrivatePart)"
    if ($FileVersion -ne $Evidence.version) { throw "Wrong runtime version: $($Dll.Name): $FileVersion" }
    Copy-Item -LiteralPath $Source -Destination (Join-Path $App $Dll.Name) -Force
}
$Site = Join-Path $App 'Lib/site-packages'
python -m pip --isolated install --index-url https://pypi.org/simple --no-compile --require-hashes `
    '--only-binary=:all:' --target $Site -r (Join-Path $PSScriptRoot 'windows-requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Pinned Windows wheels failed to install' }
"python312.zip`n.`nLib/site-packages`nimport site`n" | Set-Content -Encoding ascii -LiteralPath (Join-Path $App 'python312._pth')

$Check = @'
import ctypes
import json
from pathlib import Path
import sys

location = Path(sys.executable).parent
for name in json.loads(Path(sys.argv[1]).read_bytes())["files"]:
    module = ctypes.WinDLL(str(location / name))
    buffer = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetModuleFileNameW(ctypes.c_void_p(module._handle), buffer, len(buffer)):
        raise ctypes.WinError()
    if Path(buffer.value).resolve() != (location / name).resolve():
        raise RuntimeError(f"{name} loaded from another location: {buffer.value}")
    print(f"App-local load verified: {name}", flush=True)

import tensorflow as tf
if tf.__version__ != "2.18.1" or int(tf.constant([8, 13]).numpy().sum()) != 21:
    raise RuntimeError("Unexpected TensorFlow CPU version or result")
print(f"TensorFlow CPU {tf.__version__} arithmetic passed with the official candidate")
'@
$Check | & (Join-Path $App 'python.exe') - $EvidencePath
if ($LASTEXITCODE -ne 0) { throw 'App-local runtime or TensorFlow CPU probe failed' }
