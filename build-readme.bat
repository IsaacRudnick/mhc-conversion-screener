@echo off
REM ===================================================================
REM  MHC Conversion Screener -- documentation build.
REM
REM  Turns README.md into README.html: one self-contained file with the
REM  stylesheet inlined, a table of contents, a print layout and no
REM  external requests. Double-click it, or run it from a terminal.
REM
REM  Usage:
REM      build-readme.bat                 renders README.md
REM      build-readme.bat design.md       renders design.md as well, and
REM                                       rewrites the README's link to it
REM      build-readme.bat README.md design.md
REM
REM  Requires only Python 3.8+ on the machine. It does NOT need the
REM  .venv, pip, requirements.txt or a network connection -- the renderer
REM  in tools\md2html.py is standard library only, on purpose, so the
REM  shipped docs can be rebuilt anywhere.
REM ===================================================================

setlocal enabledelayedexpansion

REM  NOTE: every exit below is a bare "exit /b", which implicitly pops the
REM  setlocal scope. Do NOT put an explicit "endlocal" in front of one:
REM  endlocal clears RC and disables delayed expansion first, so
REM  "exit /b !RC!" would degrade to "exit /b" and report success.

REM --- always operate from the directory holding this script ---------
cd /d "%~dp0"

set "ROOT=%~dp0"
set "RENDERER=%ROOT%tools\md2html.py"
set "VENV_PY=%ROOT%.venv\Scripts\python.exe"

REM ===================================================================
REM  1. Inputs. No arguments means the default deliverable, README.md.
REM ===================================================================
set "INPUTS=%*"
if not defined INPUTS set "INPUTS=README.md"

if not exist "%RENDERER%" (
    echo [ERROR] "%RENDERER%" not found. The repository looks incomplete.
    echo(
    PAUSE
    exit /b 1
)

if not exist "%ROOT%README.md" (
    echo [ERROR] "%ROOT%README.md" not found.
    echo(
    PAUSE
    exit /b 1
)

REM ===================================================================
REM  2. Locate Python 3.8+.
REM     Prefer the project's .venv if it happens to exist, then the py
REM     launcher, then whatever "python" resolves to on PATH. Any of the
REM     three works: the renderer imports nothing outside the standard
REM     library, so the venv confers no advantage -- it is simply the
REM     interpreter most likely to be present after a run.bat run.
REM ===================================================================
set "PY_CMD="

if exist "%VENV_PY%" set "PY_CMD="%VENV_PY%""

if not defined PY_CMD (
    py -3 --version >nul 2>&1
    if not errorlevel 1 set "PY_CMD=py -3"
)

if not defined PY_CMD (
    python --version >nul 2>&1
    if not errorlevel 1 set "PY_CMD=python"
)

if not defined PY_CMD (
    echo [ERROR] No Python interpreter was found on this machine.
    echo(
    echo         Install Python for Windows from:
    echo             https://www.python.org/downloads/windows/
    echo(
    echo         During installation tick "Add python.exe to PATH", then
    echo         run this script again.
    echo(
    PAUSE
    exit /b 1
)

%PY_CMD% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] The Python found is older than 3.8.
    echo         Install a current Python and run this script again.
    echo(
    PAUSE
    exit /b 1
)

REM  The "call" prefix matters: when PY_CMD is a quoted .venv path, for /f
REM  hands cmd a string that starts with a quote and cmd eats the outer pair,
REM  leaving a mangled command line and an empty PY_VER. "call" re-parses it.
for /f "delims=" %%V in ('call %PY_CMD% -c "import sys; print(sys.version.split()[0])" 2^>nul') do set "PY_VER=%%V"
echo Using interpreter: %PY_CMD%  (Python !PY_VER!)
echo(

REM ===================================================================
REM  3. Render.
REM ===================================================================
echo Rendering: !INPUTS!
%PY_CMD% "%RENDERER%" !INPUTS!
set "RC=%ERRORLEVEL%"

echo(
if not "!RC!"=="0" (
    echo ============================================================
    echo [ERROR] The documentation build exited with code !RC!.
    echo         The message above this line is the actual error.
    echo ============================================================
    echo(
    PAUSE
    exit /b !RC!
)

PAUSE
exit /b 0
