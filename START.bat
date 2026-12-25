@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0" || (echo Could not open the EXPIM folder. & pause & exit /b 1)
call launcher\bootstrap.bat start %*
set "EXPIM_EXIT=%ERRORLEVEL%"
popd
if not "%EXPIM_EXIT%"=="0" pause
exit /b %EXPIM_EXIT%
