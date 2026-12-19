Unicode true
RequestExecutionLevel user
ManifestDPIAware true
SetCompressor /FINAL zlib
SetCompress auto
Name "Evapo-Rate"
OutFile "${SETUP_EXE}"
InstallDir "$LOCALAPPDATA\Programs\Evapo-Rate"
ShowInstDetails nevershow
ShowUninstDetails nevershow
BrandingText "Team 18  ·  Tang Lab"

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
!include "WinVer.nsh"

!define PRODUCT_VERSION "R51.2"
!define REGKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\EvapoRate"
!define OWNER_FILE "evapo-rate.install-id"
!define OWNER_ID "Evapo-Rate-Operator-51-9D83DC55"
!define MENU "$SMPROGRAMS\Evapo-Rate"

VIProductVersion "51.2.0.0"
VIAddVersionKey /LANG=1033 "ProductName" "Evapo-Rate"
VIAddVersionKey /LANG=1033 "CompanyName" "Team 18, Tang Lab"
VIAddVersionKey /LANG=1033 "LegalCopyright" "Team 18, 2026"
VIAddVersionKey /LANG=1033 "FileDescription" "Evapo-Rate setup for Windows x64"
VIAddVersionKey /LANG=1033 "FileVersion" "51.2.0.0"
VIAddVersionKey /LANG=1033 "ProductVersion" "${PRODUCT_VERSION}"

!define MUI_ICON "${APP_ICON}"
!define MUI_UNICON "${APP_ICON}"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "Install Evapo-Rate"
!define MUI_WELCOMEPAGE_TEXT "Set up the chamber controller, simulator and guides for your Windows account.$\r$\n$\r$\nInstallation folder:$\r$\n$LOCALAPPDATA\Programs\Evapo-Rate$\r$\n$\r$\nClose any open Evapo-Rate window before continuing."
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TITLE "Evapo-Rate is installed"
!define MUI_FINISHPAGE_TEXT "Open Evapo-Rate Demo from the Start menu to practice. To connect the chamber, select Evapo-Rate instead.$\r$\n$\r$\nSelect Example Plot to explore a recorded run. Both guides are in the same folder."
!define MUI_FINISHPAGE_NOREBOOTSUPPORT
!insertmacro MUI_PAGE_FINISH
!define MUI_UNCONFIRMPAGE_TEXT_TOP "Remove Evapo-Rate from this Windows account? Your recorded runs and exported files stay on the computer."
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

!macro Fail TEXT
  MessageBox MB_OK|MB_ICONSTOP "${TEXT}" /SD IDOK
  SetErrorLevel 1
  Abort
!macroend

; Only touch the fixed per-user install path. The ownership check also
; stops a copied standalone uninstaller from altering an unrelated folder.
!macro OwnsDirectory
  ClearErrors
  FileOpen $0 "$INSTDIR\${OWNER_FILE}" r
  ${If} ${Errors}
    !insertmacro Fail "Setup could not verify that this folder belongs to Evapo-Rate."
  ${EndIf}
  FileRead $0 $1
  FileClose $0
  ${If} $1 != "${OWNER_ID}"
    !insertmacro Fail "This folder belongs to another installation. Its files were left in place."
  ${EndIf}
!macroend

!macro CheckExeAvailable
  ${If} ${FileExists} "$INSTDIR\KCM-Control.exe"
    ClearErrors
    FileOpen $0 "$INSTDIR\KCM-Control.exe" a
    ${If} ${Errors}
      !insertmacro Fail "Close Evapo-Rate and Evapo-Rate Demo, then run setup again."
    ${EndIf}
    FileClose $0
  ${EndIf}
!macroend

!macro InitCommon
  SetShellVarContext current
  SetRegView 64
  System::Call 'kernel32::CreateMutexW(p0,i0,w "Local\EvapoRateInstaller9D83DC55") p.r8 ?e'
  Pop $9
  ${If} $9 == 183
    !insertmacro Fail "Another Evapo-Rate setup or uninstall is running."
  ${EndIf}
!macroend

Function .onInit
  !insertmacro InitCommon
  ${Unless} ${RunningX64}
    !insertmacro Fail "Evapo-Rate needs 64-bit Windows with x64 application support."
  ${EndUnless}
  ${Unless} ${AtLeastWin10}
    !insertmacro Fail "Evapo-Rate needs a current 64-bit Windows installation."
  ${EndUnless}
  ; Keep the install and uninstall file lists within our assigned directory,
  ; even when invoked with a third-party /D option.
  StrCpy $INSTDIR "$LOCALAPPDATA\Programs\Evapo-Rate"
  ${If} ${FileExists} "$INSTDIR\*"
    !insertmacro OwnsDirectory
  ${EndIf}
  !insertmacro CheckExeAvailable
FunctionEnd

Section "Evapo-Rate"
  SetOutPath "$INSTDIR"
  FileOpen $0 "$INSTDIR\${OWNER_FILE}" w
  FileWrite $0 "${OWNER_ID}"
  FileClose $0
  !include "${INSTALL_LIST}"
  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateDirectory "${MENU}"
  CreateShortcut "${MENU}\Evapo-Rate.lnk" "$INSTDIR\KCM-Control.exe"
  CreateShortcut "${MENU}\Evapo-Rate Demo.lnk" "$INSTDIR\KCM-Control.exe" "--preview"
  CreateShortcut "${MENU}\Example Plot.lnk" "$INSTDIR\KCM-Control.exe" "--example"
  CreateShortcut "${MENU}\Software Guide.lnk" "$INSTDIR\Evapo-Rate Software Guide.pdf"
  CreateShortcut "${MENU}\Product Manual.lnk" "$INSTDIR\Evapo-Rate Product Manual.pdf"
  WriteRegStr HKCU "${REGKEY}" "DisplayName" "Evapo-Rate"
  WriteRegStr HKCU "${REGKEY}" "DisplayVersion" "${PRODUCT_VERSION}"
  WriteRegStr HKCU "${REGKEY}" "Publisher" "Team 18, Tang Lab"
  WriteRegStr HKCU "${REGKEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${REGKEY}" "DisplayIcon" "$INSTDIR\KCM-Control.exe,0"
  WriteRegStr HKCU "${REGKEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${REGKEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${REGKEY}" "EstimatedSize" ${ESTIMATED_SIZE}
  WriteRegDWORD HKCU "${REGKEY}" "NoModify" 1
  WriteRegDWORD HKCU "${REGKEY}" "NoRepair" 1
SectionEnd

Function un.onInit
  !insertmacro InitCommon
  ${If} $INSTDIR != "$LOCALAPPDATA\Programs\Evapo-Rate"
    !insertmacro Fail "Run the uninstaller from the Evapo-Rate installation."
  ${EndIf}
  !insertmacro OwnsDirectory
  !insertmacro CheckExeAvailable
FunctionEnd

Section "Uninstall"
  Delete "${MENU}\Evapo-Rate.lnk"
  Delete "${MENU}\Evapo-Rate Demo.lnk"
  Delete "${MENU}\Example Plot.lnk"
  Delete "${MENU}\Software Guide.lnk"
  Delete "${MENU}\Product Manual.lnk"
  RMDir "${MENU}"
  !include "${UNINSTALL_LIST}"
  Delete "$INSTDIR\${OWNER_FILE}"
  Delete "$INSTDIR\Uninstall.exe"
  DeleteRegKey HKCU "${REGKEY}"
  RMDir "$INSTDIR"
SectionEnd
