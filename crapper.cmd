@echo off
rem Run crapper on Windows, creating a local virtualenv on first use.
rem A failed install leaves no stamp, so the next run repairs it.
rem Several agents may start at once: the first installs while the others
rem wait for the .venv.lock directory, then run.
setlocal
set "ROOT=%~dp0"
set "PY=%ROOT%.venv\Scripts\python.exe"
set "STAMP=%ROOT%.venv\.installed"
set "LOCK=%ROOT%.venv.lock"
if exist "%STAMP%" goto run
set /a WAITED=0
:wait
mkdir "%LOCK%" 2>nul && goto install
if exist "%STAMP%" goto run
if %WAITED% GEQ 300 goto stale
if %WAITED%==0 echo crapper: waiting for another run to finish installing .venv 1>&2
ping -n 2 127.0.0.1 >nul
set /a WAITED+=1
goto wait
:stale
echo crapper: %LOCK% has been held for 5 minutes. If no install is running, delete it and rerun. 1>&2
exit /b 1
:install
if exist "%STAMP%" goto unlock
where py >nul 2>nul
if %ERRORLEVEL%==0 (py -3 -m venv "%ROOT%.venv") else (python -m venv "%ROOT%.venv")
if not exist "%PY%" goto novenv
"%PY%" -m pip install -q -e "%ROOT%."
if errorlevel 1 goto noinstall
type nul > "%STAMP%"
:unlock
rmdir "%LOCK%"
:run
"%PY%" -m crapper %*
exit /b %ERRORLEVEL%
:novenv
rmdir "%LOCK%"
echo crapper: could not create a virtualenv. Install Python 3.11 or newer. 1>&2
exit /b 1
:noinstall
rmdir "%LOCK%"
echo crapper: installing into .venv failed. Check the network, then rerun to retry. 1>&2
exit /b 1
