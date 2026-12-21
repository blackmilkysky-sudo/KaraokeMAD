@echo off
setlocal
pushd "%~dp0"
if exist "..\runtime\python.exe" (
    "..\runtime\python.exe" -X utf8 desktop.py %*
) else (
    echo Missing bundled Python. Extract the complete portable ZIP and retry.
    pause
    popd
    exit /b 1
)
if errorlevel 1 pause
popd
