[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)] [ValidateSet('Install','Restart')] [string]$Action,
    [string]$Payload
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0

function Assert-InteractiveProfile {
    if (-not ('ConceptSphere.NvdaDesktop' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace ConceptSphere {
    public static class NvdaDesktop {
        [DllImport("user32.dll")] public static extern IntPtr GetShellWindow();
        [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    }
}
'@
    }
    $shell = [ConceptSphere.NvdaDesktop]::GetShellWindow()
    [uint32]$shellPid = 0
    if ($shell -eq [IntPtr]::Zero -or
        [ConceptSphere.NvdaDesktop]::GetWindowThreadProcessId($shell, [ref]$shellPid) -eq 0) {
        throw 'The interactive Windows desktop could not be identified. No add-ons were changed.'
    }
    $shellProcess = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$shellPid"
    if (-not $shellProcess) { throw 'The Windows shell process is unavailable.' }
    $shellOwner = Invoke-CimMethod -InputObject $shellProcess -MethodName GetOwnerSid
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    if ($shellOwner.ReturnValue -ne 0 -or $shellOwner.Sid -ne $sid) {
        throw 'Run Setup from the Windows account that uses NVDA. Alternate administrator credentials would update the wrong profile.'
    }
}

function Find-InstalledNvda {
    $directories = @(
        $env:ProgramW6432, ${env:ProgramFiles}, ${env:ProgramFiles(x86)}
    ) | Where-Object { $_ } | Select-Object -Unique
    foreach ($dir in $directories) {
        $candidate = Join-Path $dir 'NVDA\nvda.exe'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    foreach ($key in @('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\NVDA',
                        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\NVDA')) {
        $meta = Get-ItemProperty -LiteralPath $key -Name InstallLocation -ErrorAction SilentlyContinue
        if ($meta -and $meta.InstallLocation) {
            $candidate = Join-Path $meta.InstallLocation 'nvda.exe'
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
        }
    }
    throw 'An installed copy of NVDA could not be found. Its add-ons were not updated.'
}

function Get-AddonId([string]$Folder) {
    $text = [IO.File]::ReadAllText((Join-Path $Folder 'manifest.ini'))
    $names = [regex]::Matches($text, '(?m)^[ \t]*name[ \t]*=[ \t]*([^\r\n]+)')
    if ($names.Count -ne 1) { throw "Expected one add-on ID in $Folder." }
    $id = $names[0].Groups[1].Value.Trim().Trim([char[]]@('"', "'"))
    if ($id -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$' -or $id.EndsWith('.') -or
        $id -match '^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)') {
        throw "Invalid NVDA add-on folder name: $id."
    }
    return $id
}

function Install-AddonFolders([string]$Source, [string]$NvdaProfile) {
    $folders = @(Get-ChildItem -LiteralPath $Source -Directory | Sort-Object Name)
    if ($folders.Count -eq 0) { throw 'The installer does not contain any NVDA add-on folders.' }
    $target = Join-Path $NvdaProfile 'addons'
    [IO.Directory]::CreateDirectory($target) | Out-Null
    $work = Join-Path $NvdaProfile ('.ConceptSphere-addon-update-' + [Guid]::NewGuid().ToString('N'))
    $new = Join-Path $work 'new'
    $old = Join-Path $work 'backup'
    [IO.Directory]::CreateDirectory($new) | Out-Null
    [IO.Directory]::CreateDirectory($old) | Out-Null
    $ids = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $items = @()
    try {
        # Prepare every replacement before changing any live folder.
        foreach ($folder in $folders) {
            $id = Get-AddonId $folder.FullName
            if ($folder.Name -ine $id -or -not $ids.Add($id)) {
                throw "Unexpected or duplicate NVDA payload folder: $($folder.Name)."
            }
            $entry = [pscustomobject]@{
                Id = $id
                Incoming = (Join-Path $new $id)
                Backup = (Join-Path $old $id)
                Live = (Join-Path $target $id)
                MovedOld = $false
                PutNew = $false
            }
            if ((Test-Path -LiteralPath $entry.Live) -and
                -not (Test-Path -LiteralPath $entry.Live -PathType Container)) {
                throw "An existing path is not an NVDA add-on folder: $($entry.Live)."
            }
            Copy-Item -LiteralPath $folder.FullName -Destination $entry.Incoming -Recurse -Force
            if ((Get-AddonId $entry.Incoming) -ine $id) { throw "Invalid staging copy for $id." }
            $items += $entry
        }
        foreach ($entry in $items) {
            if ([IO.Directory]::Exists($entry.Live)) {
                [IO.Directory]::Move($entry.Live, $entry.Backup)
                $entry.MovedOld = $true
            }
            [IO.Directory]::Move($entry.Incoming, $entry.Live)
            $entry.PutNew = $true
        }
    } catch {
        $problem = $_.Exception.Message
        $rollback = @()
        for ($i = $items.Count - 1; $i -ge 0; $i--) {
            $entry = $items[$i]
            try {
                if ($entry.PutNew) { [IO.Directory]::Move($entry.Live, $entry.Incoming) }
                if ($entry.MovedOld) { [IO.Directory]::Move($entry.Backup, $entry.Live) }
            } catch { $rollback += $entry.Id }
        }
        if ($rollback.Count -gt 0) {
            throw "NVDA update stopped: $problem. Backups for $($rollback -join ', ') are in $old."
        }
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
        throw "NVDA update stopped and any changes were rolled back: $problem"
    }
    # Keep one copy of the replaced folders outside NVDA's live add-on directory.
    # NVDA can still have old synthesizer DLLs mapped until the upcoming restart.
    if ($items.MovedOld -contains $true) {
        Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue
        Write-Host "Previous NVDA add-on folders: $old"
    } else {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
    Write-Host "Updated $($items.Count) NVDA add-ons: $($items.Id -join ', ')"
}

function Restart-UserNvda([string]$NvdaExe) {
    # Explorer opens the shortcut from the user's desktop process, rather than
    # launching a second copy of NVDA with the elevated Setup token.
    $ticket = Join-Path ([IO.Path]::GetTempPath()) ('ConceptSphere-NVDA-restart-' + [Guid]::NewGuid().ToString('N') + '.lnk')
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($ticket)
    $shortcut.TargetPath = $NvdaExe
    $shortcut.Arguments = '-r'
    $shortcut.WorkingDirectory = [IO.Path]::GetDirectoryName($NvdaExe)
    $shortcut.Save()
    $session = [Diagnostics.Process]::GetCurrentProcess().SessionId
    $previous = @(Get-Process -Name nvda -ErrorAction SilentlyContinue |
        Where-Object { $_.SessionId -eq $session } | ForEach-Object Id)
    try {
        Start-Process -FilePath (Join-Path $env:WINDIR 'explorer.exe') -ArgumentList ('"{0}"' -f $ticket)
        $deadline = [DateTime]::UtcNow.AddSeconds(20)
        do {
            Start-Sleep -Milliseconds 250
            $next = @(Get-Process -Name nvda -ErrorAction SilentlyContinue |
                Where-Object { $_.SessionId -eq $session -and $_.Id -notin $previous })
            if ($next.Count -gt 0) {
                Start-Sleep -Milliseconds 750
                if (Get-Process -Id $next[0].Id -ErrorAction SilentlyContinue) {
                    Write-Host 'NVDA restarted in the interactive Windows session.'
                    return
                }
            }
        } while ([DateTime]::UtcNow -lt $deadline)
        throw 'The restart was requested, but a new NVDA process was not confirmed. Start or restart NVDA from the Start menu.'
    } finally {
        Remove-Item -LiteralPath $ticket -Force -ErrorAction SilentlyContinue
    }
}

try {
    Assert-InteractiveProfile
    $nvda = Find-InstalledNvda
    if ($Action -eq 'Install') {
        if (-not $Payload) { throw 'The NVDA add-on payload was not supplied.' }
        Install-AddonFolders $Payload (Join-Path $env:APPDATA 'nvda')
    } else {
        Restart-UserNvda $nvda
    }
    exit 0
} catch {
    Write-Host $_.Exception.Message
    exit 1
}
