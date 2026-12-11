<#
.SYNOPSIS
    Builds the ConceptSphere Tools NSIS installer.

.DESCRIPTION
    Reads the release version from version.txt beside this script, stages the
    AHK v2 tools and the OneDrive watcher from source into a temporary payload,
    stages the NVDA add-ons, compiles the versioned installer, and optionally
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
    [string]$AhkV2Base,
    [string]$PS2ExeModule
)

$ErrorActionPreference = 'Stop'

$InstallerRoot = $PSScriptRoot
$ProjectRoot = Split-Path -Parent $InstallerRoot
if (-not $Source) { $Source = Join-Path $ProjectRoot 'scripts\ahk\v2.0' }
if (-not $PowerShellSource) { $PowerShellSource = Join-Path $ProjectRoot 'scripts\ps1' }
if (-not $NvdaSource) { $NvdaSource = Join-Path $ProjectRoot 'scripts\py\nvda_addon\ConceptSphere' }
$Source = (Resolve-Path -LiteralPath $Source).Path
$Payload = Join-Path $StageDir 'payload'
$OutputDir = Join-Path $InstallerRoot 'Output'
$Nsi = Join-Path $InstallerRoot 'ConceptSphereTools.nsi'
$ControllerClient = Join-Path $InstallerRoot 'nvdaControllerClient64.dll'
$ToolsTaskHelper = Join-Path $InstallerRoot 'install\Sync-ConceptSphereTasks.ps1'
$AddonSourceRoot = Join-Path $ProjectRoot 'scripts\py\nvda_addon'
. (Join-Path $InstallerRoot 'Build-NvdaAddons.ps1')
$VersionFile = Join-Path $InstallerRoot 'version.txt'

function Require-Path {
    param([string]$Path, [string]$Description)
    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Missing $Description`: $Path"
    }
}

function Find-AhkV2BuildTool {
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

function Build-ConceptAhkTool {
    param([string]$Name, [string]$ScriptPath, [string]$OutputPath, [string]$Compiler, [string]$Base)

    Write-Host "Compiling $Name for this installer..."
    $Arguments = @(
        '/in',   ('"{0}"' -f $ScriptPath),
        '/out',  ('"{0}"' -f $OutputPath),
        '/base', ('"{0}"' -f $Base),
        '/silent'
    )
    $Result = Start-Process -FilePath $Compiler -WorkingDirectory (Split-Path -Parent $ScriptPath) -ArgumentList $Arguments -Wait -PassThru
    if ($Result.ExitCode -ne 0) {
        throw "$Name compilation failed with exit code $($Result.ExitCode)."
    }
    Assert-WindowsExecutable -Name $Name -Path $OutputPath
}

function Assert-WindowsExecutable {
    param([string]$Name, [string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "The compiler did not create $Name at $Path."
    }
    $Stream = [IO.File]::OpenRead($Path)
    try {
        if ($Stream.Length -lt 64 -or $Stream.ReadByte() -ne 77 -or $Stream.ReadByte() -ne 90) {
            throw "Compiler output for $Name is not a Windows executable: $Path"
        }
    } finally {
        $Stream.Dispose()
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

Require-Path $ToolsTaskHelper 'ConceptSphere task lifecycle helper'
Require-Path $ControllerClient 'NVDA controller client in installer'
if (-not $SkipAddon) {
    Require-Path $AddonSourceRoot 'NVDA add-on source directory'
    Require-Path (Join-Path $InstallerRoot 'install\Update-ConceptSphereNvdaAddons.ps1') 'NVDA update helper'
}
Require-Path (Join-Path $Source 'lib') 'AHK library folder'

$Resources = @('MiniTray.ico', 'MiniTray.ini')
foreach ($Name in $Resources) {
    Require-Path (Join-Path $Source $Name) 'tool resource'
}
$WatcherSource = Join-Path $PowerShellSource 'WatchAcctonOneDriveDesktop.ps1'
$WatcherName = 'WatchAcctonOneDriveDesktop.exe'
Require-Path $WatcherSource 'OneDrive watcher source'

# Compile only top-level AutoHotkey tools, never include-only files under lib.
$AhkScripts = @(Get-ChildItem -LiteralPath $Source -Filter '*.ahk' -File | Sort-Object Name)
$NsiSource = [IO.File]::ReadAllText($Nsi)
$InstalledBinaries = @([regex]::Matches($NsiSource,
    '(?im)^\s*File\s+"\$\{PAYLOAD\}\\([^"\\]+\.exe)"') |
    ForEach-Object { $_.Groups[1].Value } | Select-Object -Unique)
$BuiltBinaries = @($AhkScripts | ForEach-Object { $_.BaseName + '.exe' }) + @($WatcherName)
$MissingSources = @($InstalledBinaries | Where-Object { $_ -notin $BuiltBinaries })
$MissingComponents = @($BuiltBinaries | Where-Object { $_ -notin $InstalledBinaries })
if ($MissingSources.Count -or $MissingComponents.Count) {
    throw "Tool inventory differs from the installer. Missing source: $($MissingSources -join ', '). Missing installer component: $($MissingComponents -join ', ')."
}

$Ahk2ExePaths = @('AutoHotkey\Compiler\Ahk2Exe.exe', 'AutoHotkey\v2\Compiler\Ahk2Exe.exe')
$AhkCompiler = Find-AhkV2BuildTool -Override $Ahk2Exe -Program 'Ahk2Exe.exe' -RelativePaths $Ahk2ExePaths -Option '-Ahk2Exe'
$AhkBase = Find-AhkV2BuildTool -Override $AhkV2Base -Program 'AutoHotkey64.exe' -RelativePaths 'AutoHotkey\v2\AutoHotkey64.exe' -Option '-AhkV2Base'
if ($PS2ExeModule) {
    Import-Module -Name $PS2ExeModule -ErrorAction Stop
} elseif (-not (Get-Command Invoke-PS2EXE -ErrorAction SilentlyContinue)) {
    try { Import-Module -Name ps2exe -ErrorAction Stop }
    catch { throw 'The PS2EXE module is required on the Windows build machine. Install-Module ps2exe -Scope CurrentUser, or pass -PS2ExeModule.' }
}
if (-not (Get-Command Invoke-PS2EXE -ErrorAction SilentlyContinue)) {
    throw 'The selected PS2EXE module does not provide Invoke-PS2EXE.'
}

# Always build a fresh payload. Never write a generated executable beside its source.
if (Test-Path -LiteralPath $Payload) {
    Remove-Item -LiteralPath $Payload -Recurse -Force
}
New-Item -ItemType Directory -Path $Payload, (Join-Path $Payload 'lib'), (Join-Path $Payload 'ps1') -Force | Out-Null

foreach ($Name in $Resources) { Copy-Item -LiteralPath (Join-Path $Source $Name) -Destination $Payload }
Copy-Item -LiteralPath $ControllerClient -Destination $Payload
foreach ($ScriptFile in $AhkScripts) {
    $Target = Join-Path $Payload ($ScriptFile.BaseName + '.exe')
    Build-ConceptAhkTool -Name $ScriptFile.BaseName -ScriptPath $ScriptFile.FullName -OutputPath $Target -Compiler $AhkCompiler -Base $AhkBase
}
$WatcherTarget = Join-Path $Payload $WatcherName
Write-Host 'Compiling Watch Accton OneDrive Desktop for this installer...'
# The watch task is noninteractive; PS2EXE must not turn its output into dialogs.
Invoke-PS2EXE -inputFile $WatcherSource -outputFile $WatcherTarget -x64 -noConsole -noOutput -noError
Assert-WindowsExecutable -Name $WatcherName -Path $WatcherTarget

$AhkScripts | Copy-Item -Destination $Payload
Copy-Item -LiteralPath $WatcherSource -Destination (Join-Path $Payload 'ps1')
Get-ChildItem -LiteralPath (Join-Path $Source 'lib') -Filter '*.ahk' -File | Copy-Item -Destination (Join-Path $Payload 'lib')

$NvdaIds = @()
if (-not $SkipAddon) {
    $NvdaIds = @(New-ConceptNvdaAddonFolders -AddonRoot $AddonSourceRoot -PrimarySource $NvdaSource -SetupVersion $Version -Destination (Join-Path $Payload 'nvda-addons'))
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
$NsiText = Set-NsiProductVersion -Text $NsiText -FourPartVersion $Version4
$BuildId = [guid]::NewGuid().ToString('N')
$GeneratedNsi = Join-Path $InstallerRoot ('.ConceptSphereTools.{0}.generated.nsi' -f $BuildId)
$Installer = Join-Path $OutputDir "ConceptSphere-Tools-Setup-$Version.exe"
$TemporaryName = ".ConceptSphere-Tools-Setup-$BuildId.tmp.exe"
$TemporaryInstaller = Join-Path $OutputDir $TemporaryName
$NsiText = Replace-ExactlyOne -Text $NsiText -Pattern '(?im)^[ \t]*OutFile[ \t]+[^\r\n]+$' `
    -Replacement ('OutFile "Output\{0}"' -f $TemporaryName) -Description 'OutFile definition'

try {
    [IO.File]::WriteAllText($GeneratedNsi, $NsiText, [Text.UTF8Encoding]::new($false))
    Push-Location $InstallerRoot
    try {
        $NsisArgs = @("/DPAYLOAD=$Payload")
        if ($SkipAddon) { $NsisArgs += '/DNO_NVDA_ADDONS' }
        & $MakeNsis @NsisArgs $GeneratedNsi
        if ($LASTEXITCODE -ne 0) { throw "makensis failed with exit code $LASTEXITCODE" }
    } finally { Pop-Location }

    Assert-WindowsExecutable -Name 'ConceptSphere Tools installer' -Path $TemporaryInstaller
    if ($Sign) {
        $Certificate = Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert |
            Where-Object { $_.Subject -eq $CertSubject } | Select-Object -First 1
        if (-not $Certificate) { throw "No code-signing certificate matching $CertSubject was found." }
        $Signature = Set-AuthenticodeSignature -FilePath $TemporaryInstaller -Certificate $Certificate `
            -HashAlgorithm SHA256 -TimestampServer $TimestampServer
        if ($Signature.Status -ne 'Valid') { throw "Signing failed: $($Signature.StatusMessage)" }
    }

    if (Test-Path -LiteralPath $Installer -PathType Leaf) {
        $PreviousInstaller = Join-Path $OutputDir ("ConceptSphere-Tools-Setup-$Version.previous-" + $BuildId.Substring(0,8) + '.exe')
        [IO.File]::Replace($TemporaryInstaller, $Installer, $PreviousInstaller)
        Write-Host "Previous setup saved as $PreviousInstaller"
    } else {
        [IO.File]::Move($TemporaryInstaller, $Installer)
    }
} finally {
    foreach ($Temporary in @($GeneratedNsi, $TemporaryInstaller)) {
        if (Test-Path -LiteralPath $Temporary -PathType Leaf) { Remove-Item -LiteralPath $Temporary -Force }
    }
}

$Hash = Get-FileHash -LiteralPath $Installer -Algorithm SHA256
$ChecksumPath = Join-Path $InstallerRoot 'SHA256SUMS.txt'
$ChecksumTemp = Join-Path $InstallerRoot ('.SHA256SUMS-' + [Guid]::NewGuid().ToString('N') + '.tmp')
$Checksums = foreach ($ReleaseFile in @($Installer)) {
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
Write-Host "Bundled $($NvdaIds.Count) plain NVDA add-on folders for direct installation."
Write-Host "SHA256: $($Hash.Hash)"
Write-Host "Checksums: $ChecksumPath"



