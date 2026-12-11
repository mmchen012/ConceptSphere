; ConceptSphereTools.nsi -- NSIS 3 installer for the ConceptSphere AHK v2 tools
;
; Build:  makensis ConceptSphereTools.nsi     (works on Linux and Windows)
; Preferred build command:
;   powershell -ExecutionPolicy Bypass -File .\build.ps1
;
; Select the tools to install. Selected resident tools get interactive logon
; tasks automatically; one-shot tools remain on demand.

Unicode true
SetCompressor /SOLID lzma

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
!include "FileFunc.nsh"

; Payload location. build.ps1 stages outside Dropbox and passes the folder in
; as /DPAYLOAD=<path>; File directives resolve at COMPILE time, so the script
; cannot find the staging folder by itself. The fallback keeps a bare
; "makensis ConceptSphereTools.nsi" working against a local payload\ folder.
!ifndef PAYLOAD
  !define PAYLOAD "payload"
!endif

!define APPNAME    "ConceptSphere Tools"
!define APPVERSION "3.1.8"
!define PUBLISHER  "ConceptSphere"
!define STARTMENU  "ConceptSphere Tools"
!define APPREGKEY  "Software\ConceptSphere Tools"
!define REGKEY     "Software\Microsoft\Windows\CurrentVersion\Uninstall\ConceptSphereTools"

Name "${APPNAME}"
OutFile "Output\ConceptSphere-Tools-Setup-${APPVERSION}.exe"
InstallDir "$PROGRAMFILES64\ConceptSphere Tools"
InstallDirRegKey HKLM "${APPREGKEY}" "InstallDir"
RequestExecutionLevel admin   ; Program Files + scheduled tasks
ShowInstDetails show
ShowUninstDetails show

; NSIS reloads the button caption when it enters its completed page.
Var ConceptSphereCancelLabel
Var ConceptSphereSelectedTools
!ifndef NO_NVDA_ADDONS
Var ConceptSphereNvdaUpdated
Var ConceptSphereFinishPressed
!endif
MiscButtonText "< &Back" "&Next >" "$ConceptSphereCancelLabel" "&Close"

VIProductVersion "3.1.8.0"
VIAddVersionKey "ProductName"     "${APPNAME}"
VIAddVersionKey "FileDescription" "${APPNAME} installer"
VIAddVersionKey "FileVersion"     "${APPVERSION}"
VIAddVersionKey "ProductVersion"  "${APPVERSION}"
VIAddVersionKey "CompanyName"     "${PUBLISHER}"
VIAddVersionKey "LegalCopyright"  "${PUBLISHER}"

!define MUI_ABORTWARNING
!define MUI_ICON   "ConceptSphere.ico"
!define MUI_UNICON "ConceptSphere.ico"
!define MUI_COMPONENTSPAGE_SMALLDESC
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_DIRECTORY
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE ConceptSphereInstallResult
!insertmacro MUI_PAGE_INSTFILES
!ifndef NO_NVDA_ADDONS
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE ConceptSphereRecordFinish
!define MUI_FINISHPAGE_TEXT "Setup has finished installing ${APPNAME}.$\r$\n$\r$\nChoose Finish. If the NVDA add-ons were updated, Setup will restart NVDA and then close automatically."
!endif
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

; =============================================================================
;  helpers
; =============================================================================

!macro RunPS Params
  ; 64-bit PowerShell: without this a 32-bit installer gets the SysWOW64 copy.
  ${DisableX64FSRedirection}
  nsExec::ExecToLog '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass ${Params}'
  ${EnableX64FSRedirection}
!macroend

!macro AddResidentTaskIfSelected SectionId ExeName
  ${If} ${SectionIsSelected} ${SectionId}
    StrCpy $ConceptSphereSelectedTools "$ConceptSphereSelectedTools,${ExeName}"
  ${EndIf}
!macroend

; =============================================================================
;  sections -- executed in the order they appear
; =============================================================================

Section "-Prepare" SEC_PREP
  SetRegView 64
  InitPluginsDir

  ; Extract just the helper to Setup's temporary folder. Stop the existing
  ; product tasks before writing anything into Program Files.
  File "/oname=$PLUGINSDIR\Sync-ConceptSphereTasks.ps1" "install\Sync-ConceptSphereTasks.ps1"
  !insertmacro RunPS '-File "$PLUGINSDIR\Sync-ConceptSphereTasks.ps1" -Phase Stop -InstallRoot "$INSTDIR"'
  Pop $0
  ${If} $0 != 0
    SetErrorLevel 3
    Abort "Could not stop the existing ConceptSphere tasks. See the setup details and ConceptSphere-task-lifecycle.log."
  ${EndIf}

  CreateDirectory "$SMPROGRAMS\${STARTMENU}"
  SetOutPath "$INSTDIR\install"
  File "install\Register-ConceptSphereTask.ps1"
  File "install\Remove-ConceptSphereTasks.ps1"
  File "install\Sync-ConceptSphereTasks.ps1"
  SetOutPath "$INSTDIR"
  ; One shared DLL for every selected tool, including NVDA speech clients.
  File "${PAYLOAD}\nvdaControllerClient64.dll"
SectionEnd

SectionGroup /e "Tools" SEC_GRP_TOOLS

  Section "MiniTray" SEC_MINITRAY
    SetOutPath "$INSTDIR"
    File "${PAYLOAD}\MiniTray.exe"
    File "${PAYLOAD}\MiniTray.ico"
    ; Settings live in the profile (MiniTray reads %APPDATA%\MiniTray\MiniTray.ini),
    ; because only an elevated instance could write under Program Files -- and a
    ; 64-bit exe gets no UAC file virtualisation to fall back on. Seeded here so
    ; the existing rule set carries over; never overwritten.
    SetOutPath "$APPDATA\MiniTray"
    SetOverwrite off
    File "${PAYLOAD}\MiniTray.ini"
    SetOverwrite on
    SetOutPath "$INSTDIR"
    CreateShortcut "$SMPROGRAMS\${STARTMENU}\MiniTray.lnk" "$INSTDIR\MiniTray.exe"
  SectionEnd

  Section "EnhancedStartMenu" SEC_ESM
    SetOutPath "$INSTDIR"
    File "${PAYLOAD}\EnhancedStartMenu.exe"
    CreateShortcut "$SMPROGRAMS\${STARTMENU}\EnhancedStartMenu.lnk" "$INSTDIR\EnhancedStartMenu.exe"
  SectionEnd

  Section "ConceptSphereWatchdog" SEC_WATCHDOG
    SetOutPath "$INSTDIR"
    File "${PAYLOAD}\ConceptSphereWatchdog.exe"
  SectionEnd

  Section "ConsoleSelectAll" SEC_CONSOLE
    SetOutPath "$INSTDIR"
    File "${PAYLOAD}\ConsoleSelectAll.exe"
    CreateShortcut "$SMPROGRAMS\${STARTMENU}\ConsoleSelectAll.lnk" "$INSTDIR\ConsoleSelectAll.exe"
  SectionEnd

  Section "DesktopFocus" SEC_DESKTOP
    SetOutPath "$INSTDIR"
    File "${PAYLOAD}\DesktopFocus.exe"
    CreateShortcut "$SMPROGRAMS\${STARTMENU}\EVA-1.lnk" "$INSTDIR\DesktopFocus.exe"
    Delete "$SMPROGRAMS\${STARTMENU}\DesktopFocus.lnk"
  SectionEnd

  Section "MirrorFolder Sync" SEC_MIRROR_SYNC
    SetOutPath "$INSTDIR"
    File "${PAYLOAD}\MirrorFolderSync.exe"
    CreateShortcut "$SMPROGRAMS\${STARTMENU}\MirrorFolder Sync.lnk" "$INSTDIR\MirrorFolderSync.exe"
  SectionEnd

  Section "Composer Upload Speech" SEC_COMPOSER_SPEECH
    SetOutPath "$INSTDIR"
    File "${PAYLOAD}\ComposerUploadSpeech.exe"
    CreateShortcut "$SMPROGRAMS\${STARTMENU}\Composer Upload Speech.lnk" "$INSTDIR\ComposerUploadSpeech.exe"
  SectionEnd

  Section "Watch Accton OneDrive Desktop" SEC_ONEDRIVE_WATCHER
    SetOutPath "$INSTDIR"
    File "${PAYLOAD}\WatchAcctonOneDriveDesktop.exe"
    CreateShortcut "$SMPROGRAMS\${STARTMENU}\Watch Accton OneDrive Desktop.lnk" "$INSTDIR\WatchAcctonOneDriveDesktop.exe"
  SectionEnd

!ifndef NO_NVDA_ADDONS
  Section "Update NVDA add-ons" SEC_NVDA
    SetOutPath "$PLUGINSDIR\nvda-addons"
    File /r "${PAYLOAD}\nvda-addons\*"
    File "/oname=$PLUGINSDIR\Update-ConceptSphereNvdaAddons.ps1" "install\Update-ConceptSphereNvdaAddons.ps1"
    SetOutPath "$INSTDIR"
  SectionEnd
!endif

  Section /o "Source scripts" SEC_SRC
    SetOutPath "$INSTDIR\src"
    File "${PAYLOAD}\*.ahk"
    SetOutPath "$INSTDIR\src\lib"
    File "${PAYLOAD}\lib\*.ahk"
    SetOutPath "$INSTDIR\src\ps1"
    File "${PAYLOAD}\ps1\WatchAcctonOneDriveDesktop.ps1"
  SectionEnd

SectionGroupEnd

!ifndef NO_NVDA_ADDONS
Section "-Apply NVDA add-on folders" SEC_NVDA_APPLY
  ${If} ${SectionIsSelected} ${SEC_NVDA}
    DetailPrint "Updating NVDA add-on folders..."
    !insertmacro RunPS '-File "$PLUGINSDIR\Update-ConceptSphereNvdaAddons.ps1" -Action Install -Payload "$PLUGINSDIR\nvda-addons"'
    Pop $0
    ${If} $0 == 0
      StrCpy $ConceptSphereNvdaUpdated 1
      DetailPrint "NVDA add-ons updated. NVDA stays running until Setup finishes."
    ${Else}
      DetailPrint "The NVDA add-on update failed. NVDA was not restarted."
      SetErrorLevel 2
      IfSilent cs_nvda_failed
      MessageBox MB_OK|MB_ICONEXCLAMATION "The NVDA add-on update did not complete. NVDA was not restarted. See the setup details for the reason."
cs_nvda_failed:
    ${EndIf}
  ${EndIf}
SectionEnd
!endif

Section "-Recreate and start ConceptSphere tasks" SEC_TASKS
  StrCpy $ConceptSphereSelectedTools ","
  !insertmacro AddResidentTaskIfSelected ${SEC_ESM} "EnhancedStartMenu.exe"
  !insertmacro AddResidentTaskIfSelected ${SEC_MINITRAY} "MiniTray.exe"
  !insertmacro AddResidentTaskIfSelected ${SEC_CONSOLE} "ConsoleSelectAll.exe"
  !insertmacro AddResidentTaskIfSelected ${SEC_COMPOSER_SPEECH} "ComposerUploadSpeech.exe"
  !insertmacro AddResidentTaskIfSelected ${SEC_MIRROR_SYNC} "MirrorFolderSync.exe"
  !insertmacro AddResidentTaskIfSelected ${SEC_ONEDRIVE_WATCHER} "WatchAcctonOneDriveDesktop.exe"
  !insertmacro AddResidentTaskIfSelected ${SEC_WATCHDOG} "ConceptSphereWatchdog.exe"
  ; The helper recreates every selected resident task before starting any of them.
  !insertmacro RunPS '-File "$INSTDIR\install\Sync-ConceptSphereTasks.ps1" -Phase Apply -InstallRoot "$INSTDIR" -SelectedTools "$ConceptSphereSelectedTools"'
  Pop $0
  ${If} $0 != 0
    DetailPrint "One or more ConceptSphere tasks could not be started. See %TEMP%\ConceptSphere-task-lifecycle.log."
    SetErrorLevel 3
    IfSilent cs_task_failure_message_done
    MessageBox MB_OK|MB_ICONEXCLAMATION "Not all ConceptSphere scheduled tasks started. The setup details and task lifecycle log identify why."
cs_task_failure_message_done:
  ${EndIf}
SectionEnd

Section "-Post" SEC_POST
  ; (the install\ helpers were placed in -Prepare, before anything ran them)
  CreateDirectory "$SMPROGRAMS\${STARTMENU}"
  SetOutPath "$INSTDIR"
  File "ConceptSphere.ico"
  WriteUninstaller "$INSTDIR\uninstall.exe"
  CreateShortcut "$SMPROGRAMS\${STARTMENU}\Uninstall ${APPNAME}.lnk" "$INSTDIR\uninstall.exe" "" "$INSTDIR\ConceptSphere.ico" 0

  SetRegView 64
  WriteRegStr HKLM "${APPREGKEY}" "InstallDir" "$INSTDIR"
  WriteRegStr HKLM "${REGKEY}" "DisplayName"     "${APPNAME}"
  WriteRegStr HKLM "${REGKEY}" "DisplayVersion"  "${APPVERSION}"
  WriteRegStr HKLM "${REGKEY}" "Publisher"       "${PUBLISHER}"
  WriteRegStr HKLM "${REGKEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "${REGKEY}" "DisplayIcon"     "$INSTDIR\ConceptSphere.ico"
  WriteRegStr HKLM "${REGKEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKLM "${REGKEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKLM "${REGKEY}" "NoModify" 1
  WriteRegDWORD HKLM "${REGKEY}" "NoRepair" 1
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  IntFmt $0 "0x%08X" $0
  WriteRegDWORD HKLM "${REGKEY}" "EstimatedSize" "$0"
SectionEnd

; --- component descriptions --------------------------------------------------
LangString DESC_MINITRAY   ${LANG_ENGLISH} "Hide windows to the tray with Shift+Esc, plus the window sizing rules. Settings go to %APPDATA%\MiniTray."
LangString DESC_ESM        ${LANG_ENGLISH} "Start menu keyboard navigation: Escape to close, Tab into the app list, type-ahead."
LangString DESC_WATCHDOG   ${LANG_ENGLISH} "One process watching every resident component -- EnhancedStartMenu, ConsoleSelectAll and MiniTray -- and restarting any that wedges or disappears. Replaces StartMenuWatchdog. Ctrl+Alt+Shift+W for status, Ctrl+Alt+Shift+P to pause before you recompile anything."
LangString DESC_CONSOLE    ${LANG_ENGLISH} "Ctrl+Shift+A selects and copies the whole console buffer, announced through NVDA."
LangString DESC_DESKTOP    ${LANG_ENGLISH} "Opens the Desktop folder in Explorer with the item list already focused. Runs once and exits, so it gets no logon task."
LangString DESC_MIRROR_SYNC ${LANG_ENGLISH} "Runs at logon. Press Ctrl+Alt+Shift+M to synchronize your mirrors."
LangString DESC_COMPOSER_SPEECH ${LANG_ENGLISH} "Announces ChatGPT attachment uploads through NVDA. Works with normal pastes and the file picker."
LangString DESC_ONEDRIVE_WATCHER ${LANG_ENGLISH} "Installs and starts the OneDrive Desktop watcher when its existing undo backup is available."
LangString DESC_NVDA      ${LANG_ENGLISH} "Updates the bundled NVDA add-ons. Choose Finish to restart NVDA and then close Setup."
LangString DESC_SRC        ${LANG_ENGLISH} "Optional AutoHotkey and PowerShell source files. Executables are installed separately in the program folder."

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_MINITRAY}    $(DESC_MINITRAY)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_ESM}         $(DESC_ESM)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_WATCHDOG}    $(DESC_WATCHDOG)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_CONSOLE}     $(DESC_CONSOLE)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_DESKTOP}     $(DESC_DESKTOP)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_MIRROR_SYNC} $(DESC_MIRROR_SYNC)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_COMPOSER_SPEECH} $(DESC_COMPOSER_SPEECH)
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_ONEDRIVE_WATCHER} $(DESC_ONEDRIVE_WATCHER)
!ifndef NO_NVDA_ADDONS
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_NVDA}        $(DESC_NVDA)
!endif
  !insertmacro MUI_DESCRIPTION_TEXT ${SEC_SRC}         $(DESC_SRC)
!insertmacro MUI_FUNCTION_DESCRIPTION_END

Function ConceptSphereInstallResult
  IfAbort 0 concepts_install_result_done
  StrCpy $ConceptSphereCancelLabel "&Close"
concepts_install_result_done:
FunctionEnd

Function .onInit
  StrCpy $ConceptSphereCancelLabel "Cancel"
!ifndef NO_NVDA_ADDONS
  StrCpy $ConceptSphereNvdaUpdated 0
  StrCpy $ConceptSphereFinishPressed 0
!endif
  SetRegView 64
  SetShellVarContext current
FunctionEnd

!ifndef NO_NVDA_ADDONS
Function ConceptSphereRecordFinish
  StrCpy $ConceptSphereFinishPressed 1
FunctionEnd

Function .onInstSuccess
  ${If} $ConceptSphereNvdaUpdated != 1
    Return
  ${EndIf}
  ; Silent installs have no Finish page. In the GUI, require Finish.
  IfSilent cs_finish_restart
  ${If} $ConceptSphereFinishPressed != 1
    Return
  ${EndIf}
cs_finish_restart:
  ; The existing restart helper returns only once it confirms a new NVDA
  ; process, or reports a bounded failure. ExecToLog waits. Setup closes
  ; normally when this success callback returns, without another dialog.
  !insertmacro RunPS '-File "$PLUGINSDIR\Update-ConceptSphereNvdaAddons.ps1" -Action Restart'
  Pop $0
  ${If} $0 != 0
    DetailPrint "Setup could not confirm the NVDA restart. Start or restart NVDA from the Start menu."
    SetErrorLevel 2
  ${EndIf}
FunctionEnd
!endif

Function un.onInit
  StrCpy $ConceptSphereCancelLabel "Cancel"
FunctionEnd

; =============================================================================
;  uninstall
; =============================================================================

Section "Uninstall"
  SetRegView 64

  ; An uninstaller can be launched directly rather than through the Start menu,
  ; so explicitly use the same per-user shell context as the installer.
  SetShellVarContext current

  !insertmacro RunPS '-File "$INSTDIR\install\Sync-ConceptSphereTasks.ps1" -Phase Remove -InstallRoot "$INSTDIR"'
  Pop $0
  ${If} $0 != 0
    SetErrorLevel 3
    Abort "ConceptSphere tasks could not be removed. The installed files were left in place."
  ${EndIf}

  Delete "$INSTDIR\MiniTray.exe"
  Delete "$INSTDIR\MiniTray.ico"
  Delete "$INSTDIR\ConceptSphere.ico"
  Delete "$INSTDIR\EnhancedStartMenu.exe"
  Delete "$INSTDIR\ConceptSphereWatchdog.exe"
  Delete "$INSTDIR\StartMenuWatchdog.exe"      ; pre-merge build, if present
  Delete "$INSTDIR\ConsoleSelectAll.exe"
  Delete "$INSTDIR\DesktopFocus.exe"
  Delete "$INSTDIR\MirrorFolderSync.exe"
  Delete "$INSTDIR\ComposerUploadSpeech.exe"
  Delete "$INSTDIR\WatchAcctonOneDriveDesktop.exe"
  Delete "$INSTDIR\nvdaControllerClient64.dll"
  Delete "$INSTDIR\install\Register-ConceptSphereTask.ps1"
  Delete "$INSTDIR\install\Remove-ConceptSphereTasks.ps1"
  Delete "$INSTDIR\install\Sync-ConceptSphereTasks.ps1"
  RMDir  "$INSTDIR\install"
  Delete "$INSTDIR\nvda\*.nvda-addon"
  RMDir  "$INSTDIR\nvda"
  Delete "$INSTDIR\src\lib\*.ahk"
  RMDir  "$INSTDIR\src\lib"
  Delete "$INSTDIR\src\*.ahk"
  Delete "$INSTDIR\src\ps1\WatchAcctonOneDriveDesktop.ps1"
  RMDir  "$INSTDIR\src\ps1"
  RMDir  "$INSTDIR\src"
  Delete "$INSTDIR\uninstall.exe"
  RMDir  "$INSTDIR"

  Delete "$SMPROGRAMS\${STARTMENU}\*.lnk"
  RMDir  "$SMPROGRAMS\${STARTMENU}"

  ; Clean up shortcuts left by the pre-2.0 installer without touching files
  ; outside the old ConceptSphere Start menu folder.
  Delete "$SMPROGRAMS\ConceptSphere\*.lnk"
  RMDir  "$SMPROGRAMS\ConceptSphere"

  DeleteRegKey HKLM "${REGKEY}"
  DeleteRegKey HKLM "${APPREGKEY}"

  DetailPrint "If the NVDA add-on was installed, remove it in NVDA: Tools > Add-on store > Installed add-ons."

  ; %APPDATA%\MiniTray\MiniTray.ini is deliberately left alone -- losing the
  ; window rules would be worse than leaving a small file behind.
SectionEnd



