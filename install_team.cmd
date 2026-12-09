@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\git_bootstrap.ps1" --team %*
set "result=%ERRORLEVEL%"
if not "%result%"=="0" echo Installation failed. See the message above; rerun install_team.cmd to retry.
rem Start menu entry for RGBMoCap.cmd in this folder. Running setup again updates it.
if "%result%"=="0" powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $r=(Get-Location).Path; $f=Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'; $l=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $f 'RGB MoCap.lnk')); $l.TargetPath=Join-Path $r 'RGBMoCap.cmd'; $l.WorkingDirectory=$r; $l.IconLocation=(Join-Path $r 'assets\rgbmocap.ico')+',0'; $l.Description='RGB MoCap'; $l.Save(); Write-Host 'RGB MoCap was added to the Start menu.'" || echo RGB MoCap could not be added to the Start menu. Start RGBMoCap.cmd in this folder instead.
if "%~1"=="" pause
exit /b %result%
