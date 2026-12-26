@echo off
setlocal
pushd "%~dp0"
if errorlevel 1 exit /b 1
where py.exe >nul 2>nul
if not errorlevel 1 (
    py.exe -3 -m trinity lan %*
) else (
    python.exe -m trinity lan %*
)
set "RESULT=%ERRORLEVEL%"
popd
exit /b %RESULT%
