<#
.SYNOPSIS
    Builds the ConceptSphere Tools NSIS installer.

.DESCRIPTION
    Reads the release version from version.txt beside this script, stages the
    current AHK executables and sources, builds all NVDA add-ons into
    installer\NVDA-Addons, compiles the versioned installer, and optionally
    Authenticode-signs it before regenerating installer\SHA256SUMS.txt.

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
    [string]$PowerShellSource,
    [string]$NvdaSource,
    [string]$Version,
    [string]$StageDir = (Join-Path $env:TEMP 'ConceptSphereTools-build'),
    [switch]$SkipAddon,
    [switch]$Sign,
    [string]$CertSubject = 'CN=ConceptSphere',
    [string]$TimestampServer = 'http://timestamp.digicert.com',
    [string]$MakeNsis,
    [string]$Ahk2Exe,
    [string]$AhkV2Base
)

$ErrorActionPreference = 'Stop'

$InstallerRoot = $PSScriptRoot
$ProjectRoot = Split-Path -Parent $InstallerRoot
if (-not $Source) { $Source = Join-Path $ProjectRoot 'scripts\ahk\v2.0' }
if (-not $PowerShellSource) { $PowerShellSource = Join-Path $ProjectRoot 'scripts\ps1' }
if (-not $NvdaSource) { $NvdaSource = Join-Path $ProjectRoot 'scripts\py\nvda_addon\ConceptSphereTools' }
$Source = (Resolve-Path -LiteralPath $Source).Path
$Payload = Join-Path $StageDir 'payload'
$OutputDir = Join-Path $InstallerRoot 'Output'
$Nsi = Join-Path $InstallerRoot 'ConceptSphereTools.nsi'
$ControllerClient = Join-Path $InstallerRoot 'nvdaControllerClient64.dll'
$AddonSourceRoot = Join-Path $ProjectRoot 'scripts\py\nvda_addon'
$AddonOutput = Join-Path $InstallerRoot 'NVDA-Addons'
. (Join-Path $InstallerRoot 'Build-NvdaAddons.ps1')
$VersionFile = Join-Path $InstallerRoot 'version.txt'

function Require-Path {
    param([string]$Path, [string]$Description)
    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Missing $Description`: $Path"
    }
}

function Find-MirrorFolderBuildTool {
    param([string]$Override, [string]$Program, [string[]]$RelativePaths, [string]$Option)

    if ($Override) {
        if (-not (Test-Path -LiteralPath $Override -PathType Leaf)) {
            throw "Could not find $Program at '$Override'."
        }
        return (Resolve-Path -LiteralPath $Override).Path
    }
    $Roots = @($env:ProgramW6432, $env:ProgramFiles, ([Environment]::GetEnvironmentVariable('ProgramFiles(x86)')))
    if ($env:LOCALAPPDATA) { $Roots += (Join-Path $env:LOCALAPPDATA 'Programs') }
    foreach ($Root in ($Roots | Where-Object { $_ } | Select-Object -Unique)) {
        foreach ($RelativePath in $RelativePaths) {
            $Path = Join-Path $Root $RelativePath
            if (Test-Path -LiteralPath $Path -PathType Leaf) { return $Path }
        }
    }
    $Command = Get-Command $Program -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($Command) { return $Command.Source }
    throw "Could not find $Program. Install the AutoHotkey v2 64-bit compiler tools or pass $Option with the full path."
}

function Build-MirrorFolderSync {
    param([string]$ScriptPath, [string]$OutputPath, [string]$Compiler, [string]$Base)

    Write-Host 'Compiling MirrorFolder Sync for this installer...'
    $Arguments = @(
        '/in',   ('"{0}"' -f $ScriptPath),
        '/out',  ('"{0}"' -f $OutputPath),
        '/base', ('"{0}"' -f $Base),
        '/silent'
    )
    $Result = Start-Process -FilePath $Compiler -ArgumentList $Arguments -Wait -PassThru
    if ($Result.ExitCode -ne 0) {
        throw "MirrorFolder Sync compilation failed with exit code $($Result.ExitCode)."
    }
    if (-not (Test-Path -LiteralPath $OutputPath -PathType Leaf)) {
        throw 'The MirrorFolder Sync compiler did not create an executable.'
    }
    if ((Get-Item -LiteralPath $OutputPath).Length -eq 0) {
        throw 'The MirrorFolder Sync compiler created an empty executable.'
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

if (-not $Version) {
    Require-Path $VersionFile 'version file'
    $Version = (Get-Content -LiteralPath $VersionFile -Raw).Trim()
}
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
    'MiniTray.ini'
)
foreach ($Name in $PayloadFiles) {
    Require-Path (Join-Path $Source $Name) 'payload file'
}
Require-Path $ControllerClient 'NVDA controller client in installer'
Require-Path $AddonSourceRoot 'NVDA add-on source directory'
Require-Path (Join-Path $Source 'lib') 'AHK library folder'
$WatcherExe = Join-Path $PowerShellSource 'WatchAcctonOneDriveDesktop.exe'
Require-Path $WatcherExe 'compiled OneDrive watcher'

$MirrorFolderSource = Join-Path $Source 'MirrorFolderSync.ahk'
Require-Path $MirrorFolderSource 'MirrorFolder Sync source'
$Ahk2ExePaths = @('AutoHotkey\Compiler\Ahk2Exe.exe', 'AutoHotkey\v2\Compiler\Ahk2Exe.exe')
$MirrorFolderCompiler = Find-MirrorFolderBuildTool -Override $Ahk2Exe -Program 'Ahk2Exe.exe' -RelativePaths $Ahk2ExePaths -Option '-Ahk2Exe'
$MirrorFolderBase = Find-MirrorFolderBuildTool -Override $AhkV2Base -Program 'AutoHotkey64.exe' -RelativePaths 'AutoHotkey\v2\AutoHotkey64.exe' -Option '-AhkV2Base'

if (Test-Path -LiteralPath $Payload) {
    Remove-Item -LiteralPath $Payload -Recurse -Force
}
New-Item -ItemType Directory -Path $Payload, (Join-Path $Payload 'lib'), (Join-Path $Payload 'nvda') -Force | Out-Null

foreach ($Name in $PayloadFiles) {
    Copy-Item -LiteralPath (Join-Path $Source $Name) -Destination $Payload
}
Copy-Item -LiteralPath $ControllerClient -Destination $Payload
$MirrorFolderTarget = Join-Path $Payload 'MirrorFolderSync.exe'
Build-MirrorFolderSync -ScriptPath $MirrorFolderSource -OutputPath $MirrorFolderTarget -Compiler $MirrorFolderCompiler -Base $MirrorFolderBase
Copy-Item -LiteralPath $WatcherExe -Destination $Payload
Get-ChildItem -LiteralPath $Source -Filter '*.ahk' -File | Copy-Item -Destination $Payload
Get-ChildItem -LiteralPath (Join-Path $Source 'lib') -Filter '*.ahk' -File | Copy-Item -Destination (Join-Path $Payload 'lib')

$Packages = @(New-ConceptNvdaPackages -AddonRoot $AddonSourceRoot -PrimarySource $NvdaSource -SetupVersion $Version -Destination $AddonOutput -SkipAddon:$SkipAddon)
foreach ($Package in $Packages) {
    Copy-Item -LiteralPath $Package -Destination (Join-Path $Payload 'nvda')
}

if ($Payload -match '\s') {
    throw "The NSIS staging path must not contain spaces: $Payload"
}
New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null

$NsiText = [System.IO.File]::ReadAllText($Nsi).Replace("`r`n", "`n")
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
$ChecksumPath = Join-Path $InstallerRoot 'SHA256SUMS.txt'
$ChecksumTemp = Join-Path $InstallerRoot ('.SHA256SUMS-' + [Guid]::NewGuid().ToString('N') + '.tmp')
$Checksums = foreach ($ReleaseFile in @($Installer) + $Packages) {
    $EntryHash = Get-FileHash -LiteralPath $ReleaseFile -Algorithm SHA256
    $Relative = $ReleaseFile.Substring($InstallerRoot.TrimEnd('\').Length + 1).Replace('\', '/')
    "$($EntryHash.Hash.ToLowerInvariant())  $Relative"
}
try {
    [IO.File]::WriteAllLines($ChecksumTemp, [string[]]$Checksums, [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $ChecksumTemp -Destination $ChecksumPath -Force
} finally {
    if (Test-Path -LiteralPath $ChecksumTemp) { Remove-Item -LiteralPath $ChecksumTemp -Force }
}
Write-Host "Version: $Version"
Write-Host "Built: $Installer"
Write-Host "Packaged $($Packages.Count) NVDA add-ons in $AddonOutput"
Write-Host "SHA256: $($Hash.Hash)"
Write-Host "Checksums: $ChecksumPath"

