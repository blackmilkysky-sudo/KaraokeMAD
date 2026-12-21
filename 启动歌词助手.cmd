@echo off
setlocal
set "PYTHONPATH="
set "PYTHONHOME="
set "PYTHONSTARTUP="
set "PYTHONUSERBASE="
set "PYTHONNOUSERSITE=1"
set "VIRTUAL_ENV="
set "CONDA_PREFIX="
set "QT_PLUGIN_PATH="
set "QT_QPA_PLATFORM_PLUGIN_PATH="
set "IMAGEIO_FFMPEG_EXE="
set "UTATSUMUGI_RELEASE_URL=https://github.com/blackmilkysky-sudo/KaraokeMAD/releases"
pushd "%~dp0"
if exist "%~dp0runtime\pythonw.exe" (
    start "" "%~dp0runtime\pythonw.exe" -X utf8 "%~dp0app.py" %*
    popd
    exit /b 0
)
if exist "%~dp0runtime\python.exe" goto :run_console
goto :missing_runtime

:run_console
"%~dp0runtime\python.exe" -X utf8 "%~dp0app.py" %*
set "_rc=%ERRORLEVEL%"
if not "%_rc%"=="0" pause
popd
exit /b %_rc%

:missing_runtime
chcp 65001 >nul 2>&1
echo.
echo ========================================================================
echo  [歌紡ぎ / Utatsumugi] 未检测到内置便携运行环境 (runtime\python.exe)
echo  Missing bundled portable Python runtime (runtime\python.exe).
echo ========================================================================
echo.
echo  请从 GitHub Releases 下载完整便携压缩包（勿下载 Source code 源码包），
echo  完整解压后再双击本启动脚本：
echo  Please download the complete portable ZIP from Releases (not Source code),
echo  extract all files, and launch again:
echo.
echo    %UTATSUMUGI_RELEASE_URL%
echo.
set "_open_dl="
set /p "_open_dl=是否立即在浏览器中打开便携包下载页面？输入 Y 回车打开，直接回车退出 [Y/N]: "
if /i "%_open_dl%"=="Y" start "" "%UTATSUMUGI_RELEASE_URL%"
popd
exit /b 1
