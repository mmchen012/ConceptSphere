# Hide only the current user's matching Explorer Desktop namespace registration.
[CmdletBinding()]
param([switch]$Undo)
$ErrorActionPreference = 'Stop'
$label = 'OneDrive - Accton Technology Corporation'
$target = 'D:\Accton'
$root = 'HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Explorer\Desktop\NameSpace'
$backup = Join-Path $env:LOCALAPPDATA 'Accton-OneDrive-Desktop-undo.reg'

if ($Undo) {
    if (-not (Test-Path -LiteralPath $backup -PathType Leaf)) {
        throw 'No backup found. Nothing was restored.'
    }
    & reg.exe import $backup
    if ($LASTEXITCODE -ne 0) { throw 'Could not restore the Desktop registration.' }
    Write-Output 'Registration restored. Refresh or reopen Explorer.'
    return
}

if (-not (Test-Path -LiteralPath $backup -PathType Leaf)) {
    throw 'The original undo backup is missing. Nothing changed.'
}
$prefix = "[$root\"
$headers = @(Get-Content -LiteralPath $backup | Where-Object {
    $_.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -and
    $_.Substring($prefix.Length) -match '^\{[0-9a-fA-F-]{36}\}\]$'
})
if ($headers.Count -ne 1) { throw 'The undo backup does not identify exactly one Desktop entry.' }
$confirmedKey = $headers[0].Trim([char[]]'[]')
$shell = New-Object -ComObject Shell.Application
function Remove-VerifiedDuplicate {
    if (-not (Test-Path -LiteralPath ("Registry::" + $confirmedKey))) { return }
    $desktop = $shell.NameSpace(0)
    $displayed = @($desktop.Items() | Where-Object {
        $_.Name -eq $label -and ([string]$_.Path).TrimEnd([char]92) -eq $target
    })
    if ($displayed.Count -ne 1) {
        return
    }

    $matchesFound = @(Get-ChildItem -LiteralPath ("Registry::" + $root) | Where-Object {
        $id = $_.PSChildName
        if ($id -notmatch '^\{[0-9a-fA-F-]{36}\}$') { return $false }
        $cls = "Registry::HKEY_CLASSES_ROOT\CLSID\$id"
        $classKey = Get-Item -LiteralPath $cls -ErrorAction SilentlyContinue
        $names = @($_.GetValue(''))
        if ($classKey) { $names += $classKey.GetValue('') }
        if ($label -notin $names) { return $false }
        $bag = Get-Item -LiteralPath "$cls\Instance\InitPropertyBag" -ErrorAction SilentlyContinue
        $resolved = if ($bag) { $bag.GetValue('TargetFolderPath') }
        if (-not $resolved) {
            try { $resolved = $desktop.ParseName("::$id").Path } catch { $resolved = $null }
        }
        ([string]$resolved).TrimEnd([char]92) -eq $target
    })
    if ($matchesFound.Count -ne 1) {
        throw "Could not verify exactly one matching registration. Nothing changed."
    }
    $key = "$root\$($matchesFound[0].PSChildName)"
    if ($key -ne $confirmedKey) { throw 'The registration changed. Nothing removed.' }
    Remove-Item -LiteralPath ("Registry::" + $key) -Recurse
    Write-Output 'Removed the duplicate Accton OneDrive Desktop entry. Refresh Explorer with F5 if needed.'
}
Write-Output 'Watching for the duplicate. Press Ctrl+C in this PowerShell window to stop.'
while ($true) {
    Remove-VerifiedDuplicate
    Start-Sleep -Seconds 3
}
