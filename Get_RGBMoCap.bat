@echo off
setlocal DisableDelayedExpansion
rem Downloads RGB MoCap for a team PC into C:\RGBMoCap. Then run install_team.cmd there.
set "REPO=https://github.com/tegarfolder/toyxyz_RGBMocap.git"
set "TARGET=C:\RGBMoCap"
title Get RGB MoCap

rem First check that Git works on this PC.
echo Checking for Git...
call :findgit
if not defined GIT goto nogit

:gitready
for /f "delims=" %%V in ('call "%GIT%" --version') do echo Found %%V.
echo.
if exist "%TARGET%\" goto exists

echo Downloading RGB MoCap into %TARGET%...
echo.
"%GIT%" clone "%REPO%" "%TARGET%"
if errorlevel 1 goto failed
if not exist "%TARGET%\install_team.cmd" goto old

echo.
echo RGB MoCap was downloaded to %TARGET%.
echo Next, run %TARGET%\install_team.cmd to install it.
goto end

:findgit
rem Look on PATH, then where Git for Windows installs. A new install is not on
rem PATH until a new window opens. Keep only a Git that runs.
set "GIT="
for /f "delims=" %%G in ('where git.exe 2^>nul') do if not defined GIT call :trygit "%%G"
for %%G in ("%ProgramFiles%\Git\cmd\git.exe" "%ProgramW6432%\Git\cmd\git.exe" "%LocalAppData%\Programs\Git\cmd\git.exe") do if not defined GIT call :trygit "%%~G"
exit /b

:trygit
if not exist "%~1" exit /b
"%~1" --version >nul 2>nul
if errorlevel 1 exit /b
set "GIT=%~1"
exit /b

:nogit
echo Git is not installed on this PC. RGB MoCap needs it to download and update.
echo.
where winget >nul 2>nul
if errorlevel 1 goto manualgit
choice /c YN /m "Install Git for Windows now"
if errorlevel 2 goto manualgit
echo.
winget install --id Git.Git --exact --source winget
call :findgit
if defined GIT goto gitready
echo.
echo Git could not be installed.

:manualgit
echo Install Git for Windows from https://git-scm.com/download/win
echo then run this file again.
goto end

:exists
echo %TARGET% already exists, so nothing was downloaded.
echo To update RGB MoCap, run update.cmd in that folder.
echo To download it again, delete or rename %TARGET% first.
goto end

:failed
echo.
echo The download did not finish. Check the internet connection,
echo delete %TARGET% if it was created, then run this file again.
goto end

:old
echo.
echo This copy of RGB MoCap has no team setup. Ask for the latest version,
echo then delete %TARGET% and run this file again.

:end
echo.
pause
