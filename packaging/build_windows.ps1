param(
    [Parameter(Mandatory=$true)][string]$Tag,
    [Parameter(Mandatory=$true)][string]$Payload,
    [Parameter(Mandatory=$true)][string]$Output
)
$ErrorActionPreference = "Stop"
if ($Tag -notmatch '^v\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?$') {
    throw "Invalid MediaHub release tag"
}
$iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
if (!(Test-Path $iscc)) {
    choco install innosetup --yes --no-progress
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
$version = ($Tag.TrimStart("v") -split "-")[0]
$payloadPath = (Resolve-Path $Payload).Path
$outputPath = (New-Item -ItemType Directory -Force -Path $Output).FullName
& $iscc "/DAppVersion=$version" "/DPayload=$payloadPath" "/O$outputPath" "$PSScriptRoot\windows.iss"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if (!(Test-Path "$outputPath\MediaHub-Windows-Setup.exe")) { throw "Installer not created" }
