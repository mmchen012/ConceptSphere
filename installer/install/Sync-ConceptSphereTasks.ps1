#Requires -Version 5.1
<#
.SYNOPSIS
    Stop, recreate, start, or remove ConceptSphere Tools' interactive logon tasks.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)]
    [ValidateSet('Stop','Apply','Remove')][string]$Phase,
    [Parameter(Mandatory=$true)][string]$InstallRoot,
    [AllowEmptyString()][string]$SelectedTools = '',
    [string]$LogPath = (Join-Path ([IO.Path]::GetTempPath()) 'ConceptSphere-task-lifecycle.log')
)

$ErrorActionPreference = 'Stop'
$InstallRoot = [IO.Path]::GetFullPath($InstallRoot).TrimEnd([char]92)
# This is also the startup order. The watchdog must not race the other tools.
$ResidentTools = @(
    [pscustomobject]@{ Exe='EnhancedStartMenu.exe';           Name='Enhanced Start Menu';          Delay=0 }
    [pscustomobject]@{ Exe='MiniTray.exe';                    Name='MiniTray';                      Delay=20 }
    [pscustomobject]@{ Exe='ConsoleSelectAll.exe';            Name='Console Select All';            Delay=0 }
    [pscustomobject]@{ Exe='ComposerUploadSpeech.exe';        Name='Composer Upload Speech';        Delay=0 }
    [pscustomobject]@{ Exe='MirrorFolderSync.exe';            Name='MirrorFolder Sync';             Delay=0 }
    [pscustomobject]@{ Exe='WatchAcctonOneDriveDesktop.exe';  Name='Watch Accton OneDrive Desktop'; Delay=0 }
    [pscustomobject]@{ Exe='ConceptSphereWatchdog.exe';       Name='ConceptSphere Watchdog';        Delay=10 }
)
$KnownExecutables = @($ResidentTools.Exe) + @(
    'DesktopFocus.exe', 'StartMenuWatchdog.exe', 'TogglePinnedOverflow.exe', 'WindowSizer.exe', 'MiniTrayUtil.exe'
)
$KnownSources = @($KnownExecutables | ForEach-Object {
    if ($_ -eq 'WatchAcctonOneDriveDesktop.exe') { 'WatchAcctonOneDriveDesktop.ps1' }
    else { [IO.Path]::ChangeExtension($_, '.ahk') }
})
$KnownNames = @($ResidentTools.Name) + @(
    'Desktop Focus', 'DesktopFocus', 'Start Menu Watchdog', 'StartMenuWatchdog', 'ConceptSphereWatchdog',
    'MiniTrayUtil', 'Mini Tray', 'EnhancedStartMenu', 'ConsoleSelectAll', 'ComposerUploadSpeech',
    'MirrorFolderSync', 'WatchAcctonOneDriveDesktop', 'Accton OneDrive Desktop Watcher',
    'Window Sizer', 'WindowSizer', 'Toggle Pinned Overflow', 'TogglePinnedOverflow'
)
$WatchdogExecutables = @('ConceptSphereWatchdog.exe','StartMenuWatchdog.exe')
$SourceArgumentsPattern = '(?:^|[\\/"\s])(?:' + (($KnownSources | ForEach-Object { [regex]::Escape($_) }) -join '|') + ')(?=$|["\s])'
$WatchdogArgumentsPattern = '(?:^|[\\/"\s])(?:ConceptSphereWatchdog|StartMenuWatchdog)\.ahk(?=$|["\s])'

function Write-Log([string]$Text) {
    $Line = '{0}  {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Text
    Write-Host $Line
    try { Add-Content -LiteralPath $LogPath -Value $Line -Encoding UTF8 } catch { }
}

function Get-ActionLeaf([string]$Path) {
    if (-not $Path) { return '' }
    try { return [IO.Path]::GetFileName(([Environment]::ExpandEnvironmentVariables($Path)).Trim().Trim('"')) }
    catch { return '' }
}

function Test-ProductPath([string]$Path) {
    if (-not $Path) { return $false }
    if ($Path.StartsWith(($InstallRoot + '\'), [StringComparison]::OrdinalIgnoreCase)) { return $true }
    if ($env:ProgramW6432) {
        $DefaultRoot = (Join-Path $env:ProgramW6432 'ConceptSphere Tools') + '\'
        if ($Path.StartsWith($DefaultRoot, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return ($Path -match '\\ConceptSphere\\scripts\\(?:ahk\\v2\.0|ps1)\\')
}

function Get-TaskEntry($Task, $Folder) {
    $Definition = $Task.Definition
    $ProductDescription = ([string]$Definition.RegistrationInfo.Description -like 'ConceptSphere:*')
    $KnownName = ($Task.Name -in $KnownNames)
    $Owned = $false
    $Watchdog = $false
    $ImagePaths = @()
    for ($i=1; $i -le $Definition.Actions.Count; $i++) {
        $Action = $Definition.Actions.Item($i)
        if ([int]$Action.Type -ne 0) { continue } # TASK_ACTION_EXEC
        $Leaf = Get-ActionLeaf ([string]$Action.Path)
        $Image = [Environment]::ExpandEnvironmentVariables(([string]$Action.Path).Trim().Trim('"'))
        if ($Leaf -in $KnownExecutables -and ($KnownName -or $ProductDescription -or (Test-ProductPath $Image))) {
            $Owned = $true
            $Watchdog = $Watchdog -or ($Leaf -in $WatchdogExecutables)
            if ([IO.Path]::IsPathRooted($Image)) {
                try { $ImagePaths += [IO.Path]::GetFullPath($Image) } catch { }
            }
        } elseif ($Leaf -match '^(?:powershell|pwsh|cmd|AutoHotkey(?:U64|64|U32|32)?)\.exe$' -and
                  [string]$Action.Arguments -match $SourceArgumentsPattern -and
                  ($KnownName -or $ProductDescription -or [string]$Action.Arguments -match '\\ConceptSphere\\scripts\\')) {
            $Owned = $true
            $Watchdog = $Watchdog -or ([string]$Action.Arguments -match $WatchdogArgumentsPattern)
        }
    }
    if (-not $Owned -and $KnownName -and $ProductDescription) {
        $Owned = $true
    }
    if ($Task.Name -in @('ConceptSphere Watchdog','ConceptSphereWatchdog','Start Menu Watchdog','StartMenuWatchdog')) {
        $Watchdog = $true
    }
    [pscustomobject]@{ Task=$Task; Folder=$Folder; Owned=$Owned; Watchdog=$Watchdog; ImagePaths=@($ImagePaths) }
}

function Get-ProductTasks($Folder) {
    if ([string]$Folder.Path -match '^\\Microsoft(?:\\|$)') { return }
    $Tasks = $Folder.GetTasks(1) # include hidden tasks
    for ($i=1; $i -le $Tasks.Count; $i++) {
        $Entry = Get-TaskEntry ($Tasks.Item($i)) $Folder
        if ($Entry.Owned) { $Entry }
    }
    $Folders = $Folder.GetFolders(0)
    for ($i=1; $i -le $Folders.Count; $i++) {
        Get-ProductTasks ($Folders.Item($i))
    }
}

function Stop-TaskInstance($Entry) {
    $Task = $Entry.Task
    if ($Task.GetInstances(0).Count -eq 0) { return }
    Write-Log "Stopping task $($Task.Path)"
    try { $Task.Stop(0) }
    catch { if ($Task.GetInstances(0).Count -ne 0) { throw } }
    $Deadline = [DateTime]::UtcNow.AddSeconds(8)
    while ($Task.GetInstances(0).Count -ne 0) {
        if ([DateTime]::UtcNow -ge $Deadline) { throw "Task did not stop: $($Task.Path)" }
        Start-Sleep -Milliseconds 120
    }
}

function Get-OwnedProcesses([string[]]$Images, [string[]]$TaskImages) {
    foreach ($Image in $Images) {
        foreach ($Process in @(Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($Image)) -ErrorAction SilentlyContinue)) {
            $Path = $null
            try { $Path = $Process.Path } catch { } # Process may have exited.
            if ($Path -and ($Path -in $TaskImages -or (Test-ProductPath $Path))) { $Process }
        }
    }
}

function Stop-ProductProcesses([string[]]$Images, [string[]]$TaskImages) {
    foreach ($Process in @(Get-OwnedProcesses -Images $Images -TaskImages $TaskImages)) {
        Write-Log "Stopping process $($Process.ProcessName) (PID $($Process.Id))"
        try {
            $Process.Kill()
            if (-not $Process.WaitForExit(6000)) { throw "Process did not stop: $($Process.Id)" }
        } catch {
            if (Get-Process -Id $Process.Id -ErrorAction SilentlyContinue) { throw }
        }
    }
}

function Stop-ProductRuntime($Entries) {
    # Disable every product task first, so no trigger can race the upgrade.
    $Previous = @()
    try {
        foreach ($Entry in $Entries) {
            $Task = $Entry.Task
            $Previous += [pscustomobject]@{Task=$Task; Enabled=[bool]$Task.Enabled; WasRunning=($Task.GetInstances(0).Count -gt 0)}
            if ($Task.Enabled) { $Task.Enabled = $false }
        }
        $TaskImages = @($Entries | ForEach-Object { $_.ImagePaths })
        foreach ($Entry in @($Entries | Where-Object Watchdog)) { Stop-TaskInstance $Entry }
        Stop-ProductProcesses -Images $WatchdogExecutables -TaskImages $TaskImages
        foreach ($Entry in @($Entries | Where-Object { -not $_.Watchdog })) { Stop-TaskInstance $Entry }
        Stop-ProductProcesses -Images @($KnownExecutables | Where-Object { $_ -notin $WatchdogExecutables }) -TaskImages $TaskImages
    } catch {
        foreach ($PreviousTask in $Previous) {
            try {
                $PreviousTask.Task.Enabled = $PreviousTask.Enabled
                if ($PreviousTask.WasRunning -and $PreviousTask.Enabled -and $PreviousTask.Task.GetInstances(0).Count -eq 0) {
                    $null = $PreviousTask.Task.Run($null)
                }
            } catch { Write-Log "Could not restore the prior task state: $($PreviousTask.Task.Path)" }
        }
        throw
    }
}

function Remove-ProductTaskEntries($Entries) {
    foreach ($Entry in $Entries) {
        Write-Log "Removing old definition $($Entry.Task.Path)"
        $Entry.Folder.DeleteTask([string]$Entry.Task.Name, 0)
    }
}

function Confirm-SelectedNames($Selected) {
    $Tasks = $Root.GetTasks(1)
    for ($i=1; $i -le $Tasks.Count; $i++) {
        $Task = ($Tasks.Item($i))
        if ($Task.Name -in @($Selected.Name) -and -not ((Get-TaskEntry $Task $Root).Owned)) {
            throw "An unrelated task already uses the name '$($Task.Name)'. It was left unchanged."
        }
    }
}

function Register-ProductTask($Tool, [string]$Account) {
    $Exe = Join-Path $InstallRoot $Tool.Exe
    Write-Log "Registering $($Tool.Name) for $Account"
    $Definition = $Service.NewTask(0)
    $Definition.RegistrationInfo.Description = "ConceptSphere: $($Tool.Exe), started at logon."
    $Definition.Principal.UserId = $Account
    $Definition.Principal.LogonType = 3 # TASK_LOGON_INTERACTIVE_TOKEN
    $Definition.Principal.RunLevel = 1 # TASK_RUNLEVEL_HIGHEST
    $Settings = $Definition.Settings
    $Settings.AllowDemandStart = $true
    $Settings.DisallowStartIfOnBatteries = $false
    $Settings.StopIfGoingOnBatteries = $false
    $Settings.StartWhenAvailable = $true
    $Settings.MultipleInstances = 2 # TASK_INSTANCES_IGNORE_NEW
    $Settings.ExecutionTimeLimit = 'PT0S'
    $Trigger = $Definition.Triggers.Create(9) # TASK_TRIGGER_LOGON
    $Trigger.UserId = $Account
    if ($Tool.Delay -gt 0) { $Trigger.Delay = 'PT{0}S' -f $Tool.Delay }
    $Action = $Definition.Actions.Create(0) # TASK_ACTION_EXEC
    $Action.Path = $Exe
    $Action.WorkingDirectory = $InstallRoot
    # TASK_CREATE | TASK_DISABLE. Never overwrite an unrelated task, and
    # do not let a trigger start a task while other tools are still registering.
    return $Root.RegisterTaskDefinition($Tool.Name, $Definition, 10, $Account, $null, 3, $null)
}

try {
    Write-Log "=== $Phase ConceptSphere tasks under $InstallRoot ==="
    $Service = New-Object -ComObject 'Schedule.Service'
    $Service.Connect()
    $Root = $Service.GetFolder('\')

    if ($Phase -eq 'Apply') {
        $Requested = @($SelectedTools.Split(',') | Where-Object { $_ } | Select-Object -Unique)
        $Unknown = @($Requested | Where-Object { $_ -notin $ResidentTools.Exe })
        if ($Unknown.Count) { throw "Not a ConceptSphere resident tool: $($Unknown -join ', ')" }
        $Selected = @($ResidentTools | Where-Object { $_.Exe -in $Requested })
        $Account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        foreach ($Tool in $Selected) {
            $Path = Join-Path $InstallRoot $Tool.Exe
            if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { throw "Cannot register missing executable: $Path" }
        }
        Confirm-SelectedNames $Selected
    }

    $Old = @(Get-ProductTasks $Root)
    Stop-ProductRuntime $Old
    if ($Phase -eq 'Stop') {
        Write-Log "Stopped existing product tasks and released its program files."
        exit 0
    }
    Remove-ProductTaskEntries $Old
    if ($Phase -eq 'Remove') { exit 0 }

    $Problems = @()
    $Ready = @()
    foreach ($Tool in $Selected) {
        try {
            $Task = Register-ProductTask $Tool $Account
            $Actions = $Task.Definition.Actions
            $Expected = Join-Path $InstallRoot $Tool.Exe
            if ($Actions.Count -ne 1 -or [string]$Actions.Item(1).Path -ine $Expected) {
                throw "Registered action does not point at $Expected."
            }
            if ($Tool.Exe -eq 'WatchAcctonOneDriveDesktop.exe' -and
                -not (Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'Accton-OneDrive-Desktop-undo.reg') -PathType Leaf)) {
                # The watcher itself requires this existing undo file. Never fabricate it.
                $Task.Enabled = $false
                $Problems += "$($Tool.Name) was created but left disabled because its existing undo backup is missing."
                continue
            }
            $Ready += [pscustomobject]@{ Tool=$Tool; Task=$Task }
        } catch { $Problems += "$($Tool.Name): $($_.Exception.Message)" }
    }

    # Every registration is finished before any of the new tasks is launched.
    $Started = @()
    foreach ($Entry in $Ready) {
        try {
            Write-Log "Starting $($Entry.Tool.Name)"
            $Entry.Task.Enabled = $true
            $null = $Entry.Task.Run($null)
            $Started += $Entry
        } catch { $Problems += "$($Entry.Tool.Name): start request failed: $($_.Exception.Message)" }
    }
    if ($Started.Count) { Start-Sleep -Milliseconds 450 }
    $Deadline = [DateTime]::UtcNow.AddSeconds(12)
    $Waiting = @($Started)
    while ($Waiting.Count -and [DateTime]::UtcNow -lt $Deadline) {
        $Next = @()
        foreach ($Entry in $Waiting) {
            if ($Entry.Task.GetInstances(0).Count -gt 0) {
                Write-Log "Running: $($Entry.Tool.Name)"
            } else { $Next += $Entry }
        }
        $Waiting = $Next
        if ($Waiting.Count) { Start-Sleep -Milliseconds 150 }
    }
    foreach ($Entry in $Waiting) {
        $Problems += "$($Entry.Tool.Name) did not stay running (last result $($Entry.Task.LastTaskResult))."
    }
    if ($Problems.Count) {
        foreach ($Problem in $Problems) { Write-Log "ERROR: $Problem" }
        exit 1
    }
    Write-Log "All $($Ready.Count) selected resident tasks were recreated and verified running."
    exit 0
} catch {
    Write-Log "ERROR: $($_.Exception.Message)"
    exit 1
}
