@echo off
setlocal DisableDelayedExpansion
if not exist "%~dp0runtime\python.exe" (
  echo RGB MoCap is not installed. Run install.cmd first, or install_team.cmd on a team PC. 1>&2
  exit /b 1
)
"%~dp0runtime\python.exe" -I -X utf8 -u -B "%~dp0cli_boot.py" %*
exit /b %errorlevel%
