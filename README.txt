ConceptSphere Tools: root installer layout and mixed-language payloads

The ConceptSphere source folder is:
  D:\Dropbox\Private\ConceptSphere

The build reads:
  scripts\ahk\v2.0\MirrorFolderSync.ahk (compiled during the build)
  scripts\ps1\WatchAcctonOneDriveDesktop.exe (compiled PS2EXE)
  scripts\py\nvda_addon\ConceptSphereTools\manifest.ini, appModules and globalPlugins (including packages)

MirrorFolderSync.ahk invokes Synchronize All and immediately closes the
MirrorFolder window. The installer build compiles it into the temporary
payload using Ahk2Exe and the AutoHotkey v2 64-bit base. It does not start
or replace the installed helper. The other executables are still supplied
prebuilt, including the compiled OneDrive watcher.

From the ConceptSphere root:
  .\installer\build.ps1

Output:
  installer\Output\ConceptSphere-Tools-Setup-<version>.exe

Without -Version, the build uses installer\version.txt.
The watcher is an installable component. It is not started or registered
as a task by this update. The ConceptSphere watchdog is unchanged.

The build does not launch the generated installer.

