@echo off
rem Run crapper on Windows, creating a local virtualenv on first use.
rem A failed install leaves no stamp, so the next run repairs it.
setlocal
set "ROOT=%~dp0"
set "PY=%ROOT%.venv\Scripts\python.exe"
set "STAMP=%ROOT%.venv\.installed"
if exist "%STAMP%" goto run
where py >nul 2>nul
if %ERRORLEVEL%==0 (py -3 -m venv "%ROOT%.venv") else (python -m venv "%ROOT%.venv")
if not exist "%PY%" (
  echo crapper: could not create a virtualenv. Install Python 3.11 or newer. 1>&2
  exit /b 1
)
"%PY%" -m pip install -q -e "%ROOT%."
if errorlevel 1 (
  echo crapper: installing into .venv failed. Check the network, then rerun to retry. 1>&2
  exit /b 1
)
type nul > "%STAMP%"
:run
"%PY%" -m crapper %*
exit /b %ERRORLEVEL%
