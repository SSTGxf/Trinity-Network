@echo off
setlocal
pushd "%~dp0"
if errorlevel 1 exit /b 1
where py.exe >nul 2>nul
if not errorlevel 1 (
    py.exe -3 -m trinity demo %*
) else (
    where python.exe >nul 2>nul
    if errorlevel 1 (
        echo Python 3.10 or newer is required. Install Python, then rerun start.cmd.
        popd
        exit /b 1
    )
    python.exe -m trinity demo %*
)
set "RESULT=%ERRORLEVEL%"
popd
exit /b %RESULT%
