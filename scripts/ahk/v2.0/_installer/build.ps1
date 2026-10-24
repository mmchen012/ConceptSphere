<#
.SYNOPSIS
    Builds the ConceptSphere Tools NSIS installer.

.DESCRIPTION
    Reads the release version from version.txt beside this script, stages the
    current AHK executables and sources, packages the current NVDA app modules
    and global plugins, compiles the versioned installer, and optionally
    Authenticode-signs the result.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\build.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\build.ps1 -Sign

.NOTES
    Install NSIS first with: winget install --id NSIS.NSIS --exact
#>
[CmdletBinding()]
param(
    [string]$Source,
    [string]$StageDir = (Join-Path $env:TEMP 'ConceptSphereTools-build'),
    [switch]$SkipAddon,
    [switch]$Sign,
    [string]$CertSubject = 'CN=ConceptSphere',
    [string]$TimestampServer = 'http://timestamp.digicert.com',
    [string]$MakeNsis
)

$ErrorActionPreference = 'Stop'

$InstallerRoot = $PSScriptRoot
if (-not $Source) {
    $Source = Split-Path -Parent $InstallerRoot
}
$Source = (Resolve-Path -LiteralPath $Source).Path
$Payload = Join-Path $StageDir 'payload'
$OutputDir = Join-Path $InstallerRoot 'Output'
$Nsi = Join-Path $InstallerRoot 'ConceptSphereTools.nsi'
$Manifest = Join-Path $Source 'nvda_addon\manifest.ini'
$VersionFile = Join-Path $InstallerRoot 'version.txt'

function Require-Path {
    param([string]$Path, [string]$Description)
    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Missing $Description`: $Path"
    }
}

function Replace-ExactlyOne {
    param(
        [string]$Text,
        [string]$Pattern,
        [string]$Replacement,
        [string]$Description
    )

    $Regex = [regex]::new($Pattern)
    $Matches = $Regex.Matches($Text)
    if ($Matches.Count -ne 1) {
        throw "Expected exactly one $Description in ConceptSphereTools.nsi, found $($Matches.Count)."
    }
    return $Regex.Replace($Text, $Replacement, 1)
}

function Set-NsiProductVersion {
    param(
        [string]$Text,
        [string]$FourPartVersion
    )

    # Update a declaration only when it is present directly in this file.
    # Some installer variants define it inside an included .nsh file or macro;
    # inserting another declaration here would make NSIS reject the duplicate.
    $VersionPattern = '(?m)^[ \t]*VIProductVersion\b[^\r\n]*$'
    $VersionRegex = [regex]::new($VersionPattern)
    return $VersionRegex.Replace($Text, "VIProductVersion `"$FourPartVersion`"")
}

Require-Path $VersionFile 'version file'
$Version = (Get-Content -LiteralPath $VersionFile -Raw).Trim()
if ($Version -notmatch '^(0|[1-9]\d*)\.(0|[1-9]\d*)(?:\.(0|[1-9]\d*))?(?:\.(0|[1-9]\d*))?$') {
    throw "Invalid version in $VersionFile`: '$Version'. Use two to four numeric parts, such as 2.1 or 2.1.0.0."
}
$VersionParts = @($Version.Split('.') | ForEach-Object { [int]$_ })
if ($VersionParts | Where-Object { $_ -gt 65535 }) {
    throw "Invalid version in $VersionFile`: each numeric part must be between 0 and 65535."
}
$PaddedVersionParts = @($VersionParts + @(0, 0, 0, 0))
$Version4 = $PaddedVersionParts[0..3] -join '.'
$AddonName = "ConceptSphereTools-$Version.nvda-addon"
$AddonPath = Join-Path $InstallerRoot $AddonName

if (-not $MakeNsis) {
    $Candidates = @(${env:ProgramFiles(x86)}, $env:ProgramFiles) |
        Where-Object { $_ } |
        ForEach-Object { Join-Path $_ 'NSIS\makensis.exe' } |
        Where-Object { Test-Path -LiteralPath $_ }
    $MakeNsis = $Candidates | Select-Object -First 1
    if (-not $MakeNsis) {
        $Command = Get-Command makensis.exe -ErrorAction SilentlyContinue
        if ($Command) { $MakeNsis = $Command.Source }
    }
}
if (-not $MakeNsis) {
    throw 'makensis.exe was not found. Install NSIS with: winget install --id NSIS.NSIS --exact'
}
Require-Path $MakeNsis 'NSIS compiler'

Require-Path $Nsi 'NSIS script'
Require-Path (Join-Path $InstallerRoot 'ConceptSphere.ico') 'installer icon'
Require-Path (Join-Path $InstallerRoot 'install\Register-ConceptSphereTask.ps1') 'scheduled-task helper'
Require-Path (Join-Path $InstallerRoot 'install\Remove-ConceptSphereTasks.ps1') 'scheduled-task cleanup helper'

$PayloadFiles = @(
    'MiniTray.exe',
    'EnhancedStartMenu.exe',
    'ConceptSphereWatchdog.exe',
    'ConsoleSelectAll.exe',
    'DesktopFocus.exe',
    'MiniTray.ico',
    'MiniTray.ini',
    'nvdaControllerClient64.dll'
)
foreach ($Name in $PayloadFiles) {
    Require-Path (Join-Path $Source $Name) 'payload file'
}
Require-Path (Join-Path $Source 'lib') 'AHK library folder'

if ($SkipAddon) {
    Require-Path $AddonPath 'prebuilt NVDA add-on'
} else {
    Require-Path $Manifest 'NVDA add-on manifest'
    Require-Path (Join-Path $Source 'nvda_addon\appModules') 'NVDA appModules folder'
    Require-Path (Join-Path $Source 'nvda_addon\globalPlugins') 'NVDA globalPlugins folder'
}

if (Test-Path -LiteralPath $Payload) {
    Remove-Item -LiteralPath $Payload -Recurse -Force
}
New-Item -ItemType Directory -Path $Payload, (Join-Path $Payload 'lib'), (Join-Path $Payload 'nvda') -Force | Out-Null

foreach ($Name in $PayloadFiles) {
    Copy-Item -LiteralPath (Join-Path $Source $Name) -Destination $Payload
}
Get-ChildItem -LiteralPath $Source -Filter '*.ahk' -File | Copy-Item -Destination $Payload
Get-ChildItem -LiteralPath (Join-Path $Source 'lib') -Filter '*.ahk' -File | Copy-Item -Destination (Join-Path $Payload 'lib')

if (-not $SkipAddon) {
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    if (Test-Path -LiteralPath $AddonPath) {
        Remove-Item -LiteralPath $AddonPath -Force
    }
    $ManifestText = [System.IO.File]::ReadAllText($Manifest)
    $ManifestPattern = '(?m)^[ \t]*version[ \t]*=[ \t]*.*$'
    $ManifestMatches = [regex]::Matches($ManifestText, $ManifestPattern)
    if ($ManifestMatches.Count -ne 1) {
        throw "Expected exactly one version field in the NVDA manifest, found $($ManifestMatches.Count)."
    }
    $ManifestText = [regex]::Replace($ManifestText, $ManifestPattern, "version = $Version")
    $GeneratedManifest = Join-Path $StageDir 'manifest.ini'
    [System.IO.File]::WriteAllText(
        $GeneratedManifest,
        $ManifestText,
        [System.Text.UTF8Encoding]::new($false)
    )

    $Archive = [System.IO.Compression.ZipFile]::Open($AddonPath, 'Create')
    try {
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
            $Archive,
            $GeneratedManifest,
            'manifest.ini',
            [System.IO.Compression.CompressionLevel]::Optimal
        ) | Out-Null

        foreach ($Folder in 'appModules', 'globalPlugins') {
            $ModuleRoot = Join-Path $Source "nvda_addon\$Folder"
            $Modules = Get-ChildItem -LiteralPath $ModuleRoot -Filter '*.py' -File |
                Where-Object { $_.BaseName -notmatch '_BK(?:_|$)' }
            foreach ($Module in $Modules) {
                [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                    $Archive,
                    $Module.FullName,
                    "$Folder/$($Module.Name)",
                    [System.IO.Compression.CompressionLevel]::Optimal
                ) | Out-Null
            }
        }
    }
    finally {
        $Archive.Dispose()
    }
}
Copy-Item -LiteralPath $AddonPath -Destination (Join-Path $Payload 'nvda')

if ($Payload -match '\s') {
    throw "The NSIS staging path must not contain spaces: $Payload"
}
New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null

$NsiText = [System.IO.File]::ReadAllText($Nsi)
$NsiText = Replace-ExactlyOne `
    -Text $NsiText `
    -Pattern '(?m)^[ \t]*!define[ \t]+APPVERSION[ \t]+"[^"]*"[ \t]*$' `
    -Replacement "!define APPVERSION `"$Version`"" `
    -Description 'APPVERSION definition'
$NsiText = Replace-ExactlyOne `
    -Text $NsiText `
    -Pattern '(?m)^[ \t]*!define[ \t]+ADDONFILE[ \t]+"[^"]*"[ \t]*$' `
    -Replacement "!define ADDONFILE `"$AddonName`"" `
    -Description 'ADDONFILE definition'
$NsiText = Set-NsiProductVersion -Text $NsiText -FourPartVersion $Version4
$GeneratedNsi = Join-Path $InstallerRoot ('.ConceptSphereTools.{0}.generated.nsi' -f [guid]::NewGuid().ToString('N'))
[System.IO.File]::WriteAllText(
    $GeneratedNsi,
    $NsiText,
    [System.Text.UTF8Encoding]::new($false)
)

try {
    Push-Location $InstallerRoot
    try {
        & $MakeNsis "/DPAYLOAD=$Payload" $GeneratedNsi
        if ($LASTEXITCODE -ne 0) {
            throw "makensis failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        Pop-Location
    }
}
finally {
    if (Test-Path -LiteralPath $GeneratedNsi) {
        Remove-Item -LiteralPath $GeneratedNsi -Force
    }
}

$Installer = Join-Path $OutputDir "ConceptSphere-Tools-Setup-$Version.exe"
Require-Path $Installer 'compiled installer'

if ($Sign) {
    $Certificate = Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert |
        Where-Object { $_.Subject -eq $CertSubject } |
        Select-Object -First 1
    if (-not $Certificate) {
        throw "No code-signing certificate matching $CertSubject was found."
    }
    $Signature = Set-AuthenticodeSignature -FilePath $Installer -Certificate $Certificate `
        -HashAlgorithm SHA256 -TimestampServer $TimestampServer
    if ($Signature.Status -ne 'Valid') {
        throw "Signing failed: $($Signature.StatusMessage)"
    }
}

$Hash = Get-FileHash -LiteralPath $Installer -Algorithm SHA256
Write-Host "Version: $Version"
Write-Host "Built: $Installer"
Write-Host "SHA256: $($Hash.Hash)"
