@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>nul

rem Run sweep.py by its full path. The folder holding this file may have
rem Arabic, Chinese or other non-English letters; cmd cannot always change
rem into such a folder, so we never change directory at all.
set "SWEEP=%~dp0sweep.py"

if not exist "%SWEEP%" goto :noscript

set "PY="

rem 1) The py launcher knows where Python lives even when the python
rem    command on PATH is a Microsoft Store stub that refuses to start.
where py >nul 2>nul
if errorlevel 1 goto :try_python
py -3 -c "import sys" >nul 2>nul
if errorlevel 1 goto :try_python
set "PY=py -3"
goto :run

:try_python
rem 2) python from PATH, but only after proving it runs.
set "PYPATH="
for /f "delims=" %%p in ('where python 2^>nul') do if not defined PYPATH set "PYPATH=%%p"
if not defined PYPATH goto :nopython
echo "%PYPATH%" | findstr /i /c:"WindowsApps" >nul
if not errorlevel 1 goto :nopython
python -c "print(7*6)" 2>nul | findstr /x /c:"42" >nul
if errorlevel 1 goto :nopython
set "PY=python"

:run
%PY% "%SWEEP%" %*
set "RC=%ERRORLEVEL%"
if not "%~1"=="" goto :end
echo.
pause
goto :end

:noscript
echo sweep.py is missing next to sweep.bat.
echo Keep both files in the same folder and run it again.
goto :fail

:nopython
type "%~dp0python-missing.txt" 2>nul
if not errorlevel 1 goto :fail
echo.
echo Python was not found on this computer.
echo Install Python 3.8 or newer from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" during setup.
goto :fail

:fail
echo.
pause
exit /b 1

:end
exit /b %RC%
