@echo off
setlocal
cd /d "%~dp0"

set "PYTHON="
for %%P in (python python3 py) do (
    where %%P >nul 2>&1
    if not errorlevel 1 (
        set "PYTHON=%%P"
        goto :python_found
    )
)

:python_missing
echo Python 3.12 or newer is required.
echo Install Python from https://www.python.org/downloads/windows/
pause
exit /b 1

:python_found
if not exist ".venv\Scripts\python.exe" (
    echo Creating the local Python environment...
    %PYTHON% -m venv .venv
    if errorlevel 1 goto :python_missing
)

".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --upgrade pip
if errorlevel 1 (
    echo Unable to prepare pip.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo Unable to install project requirements.
    pause
    exit /b 1
)

start "" ".venv\Scripts\pythonw.exe" "app.py"
endlocal
