ConceptSphere Tools installer
=============================

Ready-to-run installer
----------------------

Run:

  Output\ConceptSphere-Tools-Setup-2.0.exe

The installer requests administrator permission and defaults to:

  Install folder: C:\Program Files\ConceptSphere Tools
  Start menu:     ConceptSphere Tools

The component page lets you choose the tools, elevated logon tasks, source
scripts, and NVDA add-on. MiniTray settings are seeded only when the user does
not already have %APPDATA%\MiniTray\MiniTray.ini.

PowerShell install command
--------------------------

  $Installer = "D:\Accton\Downloads\ConceptSphere-Tools-Setup-2.0.exe"
  Start-Process -FilePath $Installer -Verb RunAs -Wait

For a silent install, add -ArgumentList '/S'.

Rebuild the installer on Windows
--------------------------------

1. Install NSIS:

     winget install --id NSIS.NSIS --exact

2. Open PowerShell in this _installer folder.

3. Build:

     powershell -ExecutionPolicy Bypass -File .\build.ps1

The build script uses the parent v2.0 folder as its source by default. It
rebuilds ConceptSphereTools-2.0.nvda-addon from nvda_addon, excluding Python
cache files and modules whose names contain _BK. It then writes the installer
to the Output folder.

Signing
-------

The included installer is not Authenticode-signed. If a ConceptSphere code
signing certificate is installed in CurrentUser\My, rebuild and sign with:

  powershell -ExecutionPolicy Bypass -File .\build.ps1 -Sign

Verification
------------

See SHA256SUMS.txt for the SHA-256 hashes of the compiled installer and NVDA
add-on.
