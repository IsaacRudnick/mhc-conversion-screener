@echo off
REM ===================================================================
REM  MHC First-Step / Second-Step Conversion Screener -- Windows entry
REM  point (design.md section 9).
REM
REM  Works from a double-click in Explorer and from a terminal.
REM  Idempotent: pip runs only when requirements.txt changed.
REM  No admin rights required. Every path is quoted; this repo lives
REM  under a directory containing a space ("Euen Work").
REM
REM  Any arguments are passed straight through to src\main.py, so
REM      run.bat --reconfigure
REM      run.bat --full-rebuild
REM      run.bat --diff-against "output\mhc_universe_2026-07-01.csv"
REM  all work.
REM ===================================================================

setlocal enabledelayedexpansion

REM  NOTE: every exit below is a bare "exit /b", which implicitly pops the
REM  setlocal scope. Do NOT put an explicit "endlocal" in front of one:
REM  endlocal clears RC and disables delayed expansion first, so
REM  "exit /b !RC!" would degrade to "exit /b" and report success.

REM --- always operate from the directory holding this script ---------
cd /d "%~dp0"

set "ROOT=%~dp0"
set "VENV=%ROOT%.venv"
set "VENV_PY=%VENV%\Scripts\python.exe"
set "ACTIVATE=%VENV%\Scripts\activate.bat"
set "STAMP=%VENV%\.deps-stamp"
set "REQ=%ROOT%requirements.txt"
set "MAIN=%ROOT%src\main.py"

echo === MHC Conversion Screener ===
echo Working directory: "%CD%"
echo(

REM ===================================================================
REM  1. Locate Python 3.10+  (prefer the py launcher, then PATH python)
REM ===================================================================
set "PY_CMD="

py -3 --version >nul 2>&1
if not errorlevel 1 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if not errorlevel 1 set "PY_CMD=py -3"
)

if not defined PY_CMD (
    python --version >nul 2>&1
    if not errorlevel 1 (
        python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
        if not errorlevel 1 set "PY_CMD=python"
    )
)

if not defined PY_CMD (
    echo [ERROR] No Python 3.10 or newer was found on this machine.
    echo(
    echo         Install Python for Windows from:
    echo             https://www.python.org/downloads/windows/
    echo(
    echo         During installation tick "Add python.exe to PATH" and keep the
    echo         "py launcher" option enabled, then run this script again.
    echo(
    PAUSE
    exit /b 1
)

for /f "delims=" %%V in ('%PY_CMD% -c "import sys; print(sys.version.split()[0])" 2^>nul') do set "PY_VER=%%V"
echo Using interpreter: %PY_CMD%  (Python !PY_VER!)

REM ===================================================================
REM  2. Create .venv if missing
REM ===================================================================
if not exist "%VENV_PY%" (
    echo Creating virtual environment in "%VENV%" ...
    %PY_CMD% -m venv "%VENV%"
    if errorlevel 1 (
        echo(
        echo [ERROR] Failed to create the virtual environment at "%VENV%".
        echo         Check that you can write to this folder and try again.
        echo(
        PAUSE
        exit /b 1
    )
)

if not exist "%VENV_PY%" (
    echo(
    echo [ERROR] "%VENV_PY%" is missing even after venv creation.
    echo         Delete the ".venv" folder and re-run this script.
    echo(
    PAUSE
    exit /b 1
)

REM ===================================================================
REM  3. Activate the virtual environment
REM ===================================================================
if not exist "%ACTIVATE%" (
    echo(
    echo [ERROR] "%ACTIVATE%" not found -- the virtual environment looks broken.
    echo         Delete the ".venv" folder and re-run this script.
    echo(
    PAUSE
    exit /b 1
)

call "%ACTIVATE%"
if errorlevel 1 (
    echo(
    echo [ERROR] Could not activate the virtual environment.
    echo(
    PAUSE
    exit /b 1
)

REM ===================================================================
REM  4. Install dependencies ONLY when requirements.txt is newer than
REM     .venv\.deps-stamp.
REM
REM     Timestamp arithmetic in pure batch is unreliable, so instead the
REM     stamp file stores requirements.txt's own "last modified + size"
REM     signature; a plain string comparison then tells us whether the
REM     file changed since the last successful install.
REM ===================================================================
if not exist "%REQ%" (
    echo(
    echo [ERROR] "%REQ%" not found. The repository looks incomplete.
    echo(
    PAUSE
    exit /b 1
)

set "REQ_SIG="
for %%I in ("%REQ%") do set "REQ_SIG=%%~tI %%~zI"

set "OLD_SIG="
if exist "%STAMP%" (
    for /f "usebackq delims=" %%L in ("%STAMP%") do set "OLD_SIG=%%L"
)

if "!OLD_SIG!"=="!REQ_SIG!" (
    echo Dependencies up to date ^(requirements.txt unchanged^); skipping pip.
) else (
    echo Installing dependencies ^(this happens only after requirements.txt changes^)...
    python -m pip install --upgrade pip
    if errorlevel 1 (
        echo(
        echo [ERROR] "python -m pip install --upgrade pip" failed.
        echo         Check your network connection / proxy settings.
        echo(
        PAUSE
        exit /b 1
    )
    python -m pip install -r "%REQ%"
    if errorlevel 1 (
        echo(
        echo [ERROR] "python -m pip install -r requirements.txt" failed.
        echo         Nothing was stamped, so the next run will retry the install.
        echo(
        PAUSE
        exit /b 1
    )
    REM Stamp only after a *successful* install.
    >"%STAMP%" echo !REQ_SIG!
    echo Dependencies installed; wrote "%STAMP%".
)
echo(

REM ===================================================================
REM  5. Run the pipeline. %* passes every argument through untouched.
REM ===================================================================
python "src\main.py" %*
set "RC=%ERRORLEVEL%"

REM ===================================================================
REM  6. Report. Both paths PAUSE so a double-click user can read the
REM     result. main.py prints its own output paths on stdout, so they
REM     have already scrolled by above -- no naming logic is duplicated
REM     here.
REM ===================================================================
echo(
if not "!RC!"=="0" (
    echo ============================================================
    echo [ERROR] The screener exited with code !RC!.
    echo         The messages above this line are the actual error.
    echo         Re-run with -v for a verbose log, or with --reconfigure
    echo         if the problem is a bad answer in config.yaml.
    echo ============================================================
    echo(
    PAUSE
    exit /b !RC!
)

echo ============================================================
echo Done. The output files are listed above ^(CSV + XLSX^).
echo ============================================================
echo(
PAUSE
exit /b 0
