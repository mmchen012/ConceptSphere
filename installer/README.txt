ConceptSphere Tools installer
=============================

Ready-to-run installer
----------------------

Run:

  Output\ConceptSphere-Tools-Setup-<version>.exe

The installer requests administrator permission and defaults to:

  Install folder: C:\Program Files\ConceptSphere Tools
  Start menu:     ConceptSphere Tools

The component page lets you choose the tools, optional source scripts, and
the NVDA add-on update. Setup stops the existing ConceptSphere scheduled tasks
before replacing program files. It then recreates the logon tasks for the
selected resident tools and starts them immediately, with the watchdog last.
DesktopFocus opens Explorer once and has no logon task.

The OneDrive Desktop watcher requires its existing undo backup in
%LOCALAPPDATA%\Accton-OneDrive-Desktop-undo.reg. If absent, its selected task
is created but left disabled, and Setup reports the condition. Other selected
tasks are started. Task lifecycle details are logged to
%TEMP%\ConceptSphere-task-lifecycle.log.

The NVDA component copies all add-on source folders bundled from
scripts\py\nvda_addon into %APPDATA%\nvda\addons. Only the matching add-on
folders are replaced. Other add-ons and NVDA settings are left in place.
NVDA stays running through the final Setup page. After a successful add-on
update, Finish restarts NVDA in the interactive Windows session and waits
for the new NVDA process before closing Setup. No second button press is
needed. Run Setup from that Windows account.

MiniTray settings are seeded only when the user does not already have
%APPDATA%\MiniTray\MiniTray.ini.

PowerShell install command
--------------------------

  $Version = (Get-Content -LiteralPath .\version.txt -Raw).Trim()
  $Installer = Join-Path $PWD "Output\ConceptSphere-Tools-Setup-$Version.exe"
  Start-Process -FilePath $Installer -Verb RunAs -Wait

For a silent install, add -ArgumentList '/S'.

Rebuild the installer on Windows
--------------------------------

1. Install NSIS:

     winget install --id NSIS.NSIS --exact

2. Install Ahk2Exe and the 64-bit AutoHotkey v2 base. Install PS2EXE on the
   Windows build machine if it is not already present:

     Install-Module ps2exe -Scope CurrentUser

   Use -Ahk2Exe, -AhkV2Base, or -PS2ExeModule for nonstandard locations.

3. Open PowerShell in this installer folder.

4. Build:

     powershell -ExecutionPolicy Bypass -File .\build.ps1

The build script locates the project root one level above this folder. It
compiles each top-level AHK tool and the OneDrive watcher from source into
a temporary payload. It does not need or write executables in scripts. Setup
installs the binaries in the program folder, and optional source copies
under its separate src folder. Setup extracts one shared NVDA controller DLL
into the program folder. It bundles the manifest-based add-on folders
from scripts\py\nvda_addon.
The build preserves their nested package paths and excludes caches, archives,
and backup modules. It does not generate .nvda-addon installers.

The build uses version.txt unless you pass -Version, and writes the compiled
installer to Output. Pass -NvdaSource only to build from a different source
folder for the primary ConceptSphereTools add-on. Use -SkipAddon to omit the
NVDA component from this build.

Signing
-------

The included installer is not Authenticode-signed. If a ConceptSphere code
signing certificate is installed in CurrentUser\My, rebuild and sign with:

  powershell -ExecutionPolicy Bypass -File .\build.ps1 -Sign

Verification
------------

See SHA256SUMS.txt for the SHA-256 hash of the compiled installer.



