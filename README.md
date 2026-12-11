# ConceptSphere Tools

ConceptSphere Tools is a Windows installer for desktop and keyboard utilities,
including MirrorFolder Sync, the Accton OneDrive Desktop watcher, and the
bundled NVDA add-ons. The project lives at
`D:\Dropbox\Private\ConceptSphere`.

## Source and installed files

- `scripts\ahk\v2.0` holds seven AutoHotkey v2 tool entry points and their
  source dependencies.
- `scripts\ps1\WatchAcctonOneDriveDesktop.ps1` is the source for the OneDrive
  watcher.
- `scripts\py\nvda_addon` holds the NVDA add-on packages in source form.
- `installer\Output` holds the built setup program.

The build compiles the seven AutoHotkey tools and the PowerShell watcher
from source into a temporary payload. It does not need or create prebuilt
EXEs in `scripts`. Setup installs the selected executables and any runtime
dependencies, including the NVDA controller DLL, under
`C:\Program Files\ConceptSphere Tools` by default.

## Build on Windows

Install NSIS, Ahk2Exe, and the AutoHotkey v2 64-bit base. Install PS2EXE
from Windows PowerShell if it is not already available.

```powershell
Install-Module ps2exe -Scope CurrentUser
```

From the ConceptSphere root, run this in Windows PowerShell.

```powershell
.\installer\build.ps1
```

The build takes its default version from `installer\version.txt`, writes
`installer\Output\ConceptSphere-Tools-Setup-<version>.exe`, and records
its SHA-256 in `installer\SHA256SUMS.txt`. Building does not run Setup or
change the installed tasks. See [installer build notes](installer/README.txt)
for signing, custom tool paths, and the NVDA build option.

## Install or upgrade

Run Setup from the Windows account that will use the tools and accept the
administrator prompt. Setup disables and stops the existing ConceptSphere
scheduled tasks before replacing program files. It then recreates the logon
tasks for the selected resident tools, starts them immediately with the
watchdog last, and checks that they are running. Unrelated scheduled tasks
are left alone.

The resident tools are Enhanced Start Menu, MiniTray, Console Select All,
Composer Upload Speech, MirrorFolder Sync, Watch Accton OneDrive Desktop,
and ConceptSphere Watchdog. DesktopFocus is launched on demand and exits,
so it does not have a logon task.

The OneDrive watcher requires the existing
`%LOCALAPPDATA%\Accton-OneDrive-Desktop-undo.reg` backup. If the backup
is missing, Setup reports it and leaves that task disabled. For task
startup details, see Setup's log and
`%TEMP%\ConceptSphere-task-lifecycle.log`.

MirrorFolder Sync runs in the background. Press **Ctrl+Alt+Shift+M** to
invoke Synchronize All. The helper closes the MirrorFolder window after
invoking the command.
