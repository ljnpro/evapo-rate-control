@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "JOB=%~1"
if not defined JOB set "JOB=build"
if /i "%JOB%"=="build" goto prepare
if /i "%JOB%"=="preview" goto prepare
if /i "%JOB%"=="test" goto prepare
if /i "%JOB%"=="installer" goto prepare
echo Usage: build.cmd [build^|preview^|test^|installer]
exit /b 2
:prepare
set PYTHONHOME=
set PYTHONPATH=
set QT_PLUGIN_PATH=
set QML_IMPORT_PATH=
set QML2_IMPORT_PATH=
set PYTHONNOUSERSITE=1
set PYTHONUTF8=1
if not exist "build" mkdir "build"
if not exist "offline" mkdir "offline"
set "KIT=offline\Evapo-Rate-Windows-Toolchain.zip"
if not exist "%KIT%" (
    echo Fetching the pinned x64 toolchain...
    curl.exe -fL --retry 2 --output "%KIT%.part" "https://github.com/ljnpro/evapo-rate-control/releases/download/toolchain-v1/Evapo-Rate-Windows-Toolchain.zip" || exit /b 1
    move /Y "%KIT%.part" "%KIT%" >nul || exit /b 1
)
powershell.exe -NoProfile -NonInteractive -Command "if ((Get-FileHash -LiteralPath $env:KIT -Algorithm SHA256).Hash -ne (Get-Content -Raw packaging/toolchain.sha256).Trim()){Write-Error 'Toolchain checksum failed. Remove the bad archive and retry.'; exit 1}" || exit /b 1
set "STAGE=build\stage-%RANDOM%-%RANDOM%"
mkdir "%STAGE%" || exit /b 1
tar.exe -xf "%KIT%" -C "%STAGE%" || exit /b 1
for %%f in ("%STAGE%\runtime\*.tar.gz") do tar.exe -xzf "%%~ff" -C "%STAGE%" || exit /b 1
"%STAGE%\python\python.exe" -I -B packaging\windows_build.py "%STAGE%" "%JOB%"
exit /b %ERRORLEVEL%
