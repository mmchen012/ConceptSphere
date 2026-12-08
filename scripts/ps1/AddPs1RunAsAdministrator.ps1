#requires -Version 5.1
<#
.SYNOPSIS
Adds Run with PowerShell Administrator below Run with PowerShell in the classic .ps1 menu.
.DESCRIPTION
Installs for the current Windows user. Setup itself does not require elevation.
The new menu item uses the same PowerShell executable as the existing item,
prompts through Windows UAC, and leaves its console open for script output.
Use -Remove to remove this entry. Other menu commands and file associations are left in place.
#>
[CmdletBinding(DefaultParameterSetName = 'Install')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Invoke')]
    [string]$RunScript,
    [Parameter(Mandatory, ParameterSetName = 'Remove')]
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    throw 'This installer runs on Windows.'
}

if ($PSCmdlet.ParameterSetName -eq 'Invoke') {
    $scriptFile = Get-Item -LiteralPath $RunScript
    if ($scriptFile -isnot [IO.FileInfo] -or $scriptFile.Extension -ine '.ps1') {
        throw 'Select exactly one PowerShell script (.ps1).'
    }

    $exeName = if ($PSVersionTable.PSEdition -eq 'Desktop') { 'powershell.exe' } else { 'pwsh.exe' }
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = Join-Path $PSHOME $exeName
    $start.UseShellExecute = $true
    $start.Verb = 'runas'
    $start.WorkingDirectory = $scriptFile.DirectoryName
    # Explorer and PowerShell both pass the script path as a file argument, not as code.
    $start.Arguments = '-NoLogo -NoProfile -NoExit -File "{0}"' -f $scriptFile.FullName
    try {
        $child = [Diagnostics.Process]::Start($start)
        if ($null -ne $child) { $child.Dispose() }
    }
    catch {
        for ($cause = $_.Exception; $null -ne $cause; $cause = $cause.InnerException) {
            if ($cause -is [ComponentModel.Win32Exception] -and $cause.NativeErrorCode -eq 1223) { return }
        }
        throw
    }
    return
}

function Send-AssociationChanged {
    try {
        if (-not ('ConceptSphere.Ps1Menu.Shell' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace ConceptSphere.Ps1Menu {
    public static class Shell {
        [DllImport("shell32.dll")]
        public static extern void SHChangeNotify(uint eventId, uint flags, IntPtr item1, IntPtr item2);
    }
}
'@
        }
        [ConceptSphere.Ps1Menu.Shell]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)
    }
    catch { Write-Warning 'Open a new File Explorer window if the menu has not refreshed.' }
}

function Get-UpdatedVerbOrder([string]$Current, [string[]]$Siblings, [string]$Anchor, [string]$NewVerb) {
    $entries = [Collections.Generic.List[string]]::new()
    foreach ($name in ($Current -split '[,\s]+')) {
        if ($name -and $name -ine $NewVerb) { $entries.Add($name) }
    }
    if ($entries -notcontains $Anchor) {
        # Keep the existing priority list, followed by the normal order of the other verbs.
        if ($entries.Count -eq 0) { $entries.Add('open') }
        [Array]::Sort($Siblings, [Collections.IComparer][StringComparer]::OrdinalIgnoreCase)
        foreach ($name in $Siblings) {
            if ($name -notmatch '[,\s]' -and $name -ine $NewVerb -and $entries -notcontains $name) {
                $entries.Add($name)
            }
            if ($name -ieq $Anchor) { break }
        }
    }
    for ($i = 0; $i -lt $entries.Count; $i++) {
        if ($entries[$i] -ieq $Anchor) {
            $entries.Insert($i + 1, $NewVerb)
            return ($entries -join ',')
        }
    }
    throw 'Windows did not report its Run with PowerShell entry. No menu changes were made.'
}

$shellPath = 'SystemFileAssociations\.ps1\Shell'
$userPath = "Software\Classes\$shellPath"
$anchor = 'Windows.PowerShell.Run'
$verb = 'Windows.PowerShell.Run.ConceptSphere.Administrator'
$label = 'Run with PowerShell Administrator'
$launcherDir = Join-Path $env:LOCALAPPDATA 'ConceptSphere\Ps1RunAsMenu'
$launcher = Join-Path $launcherDir 'Invoke-Ps1RunAsAdministrator.ps1'
$view = if ([Environment]::Is64BitOperatingSystem) { 'Registry64' } else { 'Registry32' }
$user = [Microsoft.Win32.RegistryKey]::OpenBaseKey('CurrentUser', $view)

if ($Remove) {
    $shell = $user.OpenSubKey($userPath, $true)
    if ($null -ne $shell) {
        try {
            $old = [string]$shell.GetValue('', '')
            $parts = @($old -split '[,\s]+' | Where-Object { $_ -and $_ -ine $verb })
            if (($old -split '[,\s]+') -contains $verb) { $shell.SetValue('', ($parts -join ','), 'String') }
            $shell.DeleteSubKeyTree($verb, $false)
        }
        finally { $shell.Dispose() }
    }
    if (Test-Path -LiteralPath $launcher -PathType Leaf) { Remove-Item -LiteralPath $launcher }
    $user.Dispose()
    Send-AssociationChanged
    Write-Output "Removed $label for the current user."
    return
}

$classes = [Microsoft.Win32.RegistryKey]::OpenBaseKey('ClassesRoot', $view)
$mergedShell = $classes.OpenSubKey($shellPath)
if ($null -eq $mergedShell) { throw 'Windows did not report a PowerShell script menu. No menu changes were made.' }
$normal = $mergedShell.OpenSubKey("$anchor\command")
if ($null -eq $normal) { throw 'Windows did not report its Run with PowerShell command. No menu changes were made.' }
try { $normalCommand = [Environment]::ExpandEnvironmentVariables([string]$normal.GetValue('', '')) }
finally { $normal.Dispose() }

$exeMatch = [regex]::Match($normalCommand, '^\s*(?:"(?<exe>[^"]+)"|(?<exe>[^"\r\n]+?\.exe))(?=\s|$)', 'IgnoreCase')
if (-not $exeMatch.Success) { throw 'Could not identify the executable used by Run with PowerShell. No menu changes were made.' }
$engine = $exeMatch.Groups['exe'].Value
if ($engine -ieq 'powershell.exe') {
    $engine = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
}
elseif ($engine -ieq 'pwsh.exe') {
    $engine = (Get-Command pwsh.exe -CommandType Application -TotalCount 1).Source
}
if ($engine -notmatch '^[a-z]:[\\/]' -or [IO.Path]::GetFileName($engine) -notin @('powershell.exe', 'pwsh.exe') -or
    -not (Test-Path -LiteralPath $engine -PathType Leaf)) {
    throw 'Run with PowerShell does not point to an available PowerShell executable. No menu changes were made.'
}
$newOrder = Get-UpdatedVerbOrder ([string]$mergedShell.GetValue('', '')) ($mergedShell.GetSubKeyNames()) $anchor $verb
$mergedShell.Dispose()

[void][IO.Directory]::CreateDirectory($launcherDir)
if ($PSCommandPath -ine $launcher) { Copy-Item -LiteralPath $PSCommandPath -Destination $launcher -Force }
$launchCommand = '"{0}" -NoLogo -NoProfile -File "{1}" -RunScript "%1"' -f $engine, $launcher
$shell = $user.CreateSubKey($userPath)
$previousOrder = $shell.GetValue('', $null)
$previousKind = if ($null -ne $previousOrder) { $shell.GetValueKind('') }
$hadVerb = $shell.GetSubKeyNames() -contains $verb
try {
    $menu = $shell.CreateSubKey($verb)
    try {
        $menu.SetValue('', $label, 'String')
        $menu.SetValue('HasLUAShield', '', 'String')
        $menu.SetValue('MultiSelectModel', 'Single', 'String')
        $cmd = $menu.CreateSubKey('command')
        try { $cmd.SetValue('', $launchCommand, 'String') }
        finally { $cmd.Dispose() }
    }
    finally { $menu.Dispose() }
    $shell.SetValue('', $newOrder, 'String')

    $effective = $classes.OpenSubKey($shellPath)
    try {
        $words = @([string]$effective.GetValue('', '') -split '[,\s]+')
        $anchorIndex = -1
        for ($i = 0; $i -lt $words.Count; $i++) { if ($words[$i] -ieq $anchor) { $anchorIndex = $i; break } }
        $check = $effective.OpenSubKey("$verb\command")
        try {
            if ($anchorIndex -lt 0 -or $anchorIndex + 1 -ge $words.Count -or $words[$anchorIndex + 1] -ine $verb -or
                $null -eq $check -or $check.GetValue('', '') -cne $launchCommand) {
                throw 'Windows did not report the expected per-user menu order and command.'
            }
        }
        finally { if ($null -ne $check) { $check.Dispose() } }
    }
    finally { $effective.Dispose() }
}
catch {
    if ($null -eq $previousOrder) { $shell.DeleteValue('', $false) }
    else { $shell.SetValue('', $previousOrder, $previousKind) }
    if (-not $hadVerb) { $shell.DeleteSubKeyTree($verb, $false) }
    throw
}
finally {
    $shell.Dispose()
    $classes.Dispose()
    $user.Dispose()
}

Send-AssociationChanged
Write-Output "Installed $label immediately after Run with PowerShell in the classic .ps1 menu order."
