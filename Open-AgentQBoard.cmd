@echo off
setlocal
pushd "%~dp0" || exit /b 1
set PYTHONDONTWRITEBYTECODE=1
for %%P in (".venv\Scripts\python.exe" "py -3" "python") do (
  %%~P -B -c "import sys;sys.exit(sys.version_info[:2] < (3,11))" >nul 2>&1
  if not errorlevel 1 (
    %%~P -B -m tools.agentq_board --open %*
    if errorlevel 1 goto fail
    popd
    exit /b 0
  )
)
echo Install Python 3.11 or newer and try again.
:fail
popd
pause
exit /b 1