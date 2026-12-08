ConceptSphere Tools installer
=============================

Ready-to-run installer
----------------------

Run:

  Output\ConceptSphere-Tools-Setup-<version>.exe

The installer requests administrator permission and defaults to:

  Install folder: C:\Program Files\ConceptSphere Tools
  Start menu:     ConceptSphere Tools

The component page lets you choose the tools, elevated logon tasks, source
scripts, and NVDA add-on. MiniTray settings are seeded only when the user does
not already have %APPDATA%\MiniTray\MiniTray.ini.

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

2. Have Ahk2Exe and the AutoHotkey v2 64-bit base installed. The build
   compiles MirrorFolder Sync into its temporary payload. Use -Ahk2Exe
   and -AhkV2Base for nonstandard compiler or base locations.

3. Open PowerShell in this installer folder.

4. Build:

     powershell -ExecutionPolicy Bypass -File .\build.ps1

The build script locates the project root one level above this folder. It
reads AHK tools from scripts\ahk\v2.0, the compiled OneDrive watcher from
scripts\ps1, and the ConceptSphereTools NVDA add-on from scripts\py\nvda_addon\ConceptSphereTools. The add-on
preserves the nested Python package paths and excludes caches and backup
modules. The installed add-on package still goes under the installed
ConceptSphere Tools folder's nvda subfolder.

The build uses version.txt unless you pass -Version, and writes the compiled
installer to Output. Pass -NvdaSource only to build from a different source
folder.

Signing
-------

The included installer is not Authenticode-signed. If a ConceptSphere code
signing certificate is installed in CurrentUser\My, rebuild and sign with:

  powershell -ExecutionPolicy Bypass -File .\build.ps1 -Sign

Verification
------------

See SHA256SUMS.txt for the SHA-256 hashes of the compiled installer and NVDA
add-on.

