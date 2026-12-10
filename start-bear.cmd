@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
".venv\Scripts\python.exe" -X utf8 -m agents.main %*
set "bear_exit=%errorlevel%"
popd
exit /b %bear_exit%
