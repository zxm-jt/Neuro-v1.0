@echo off
rem ===========================================================================
rem run_bridge.bat -- start the fly-brain bridge (self-contained inside neuro)
rem ===========================================================================
rem Everything now lives in the desktop-pet folder:
rem   code   <project>\flybridge
rem   data   <project>\flybridge\data   (brain.npz + weights.npz, ~247 MB)
rem   python Neuro's own interpreter (numba + flybrain installed into it)
rem No dependency on D:\flybrain anymore (2026-11-20).
rem
rem Keep this file ASCII-only (cmd parses these lines with the OEM codepage).
rem ===========================================================================
setlocal
chcp 65001 >nul
cd /d %~dp0..

rem Neuro's backend interpreter (same one main.js resolves). Override with NEURO_PY.
if not defined NEURO_PY set "NEURO_PY=python"
if not exist "%NEURO_PY%" (
    where python >nul 2>nul
    if errorlevel 1 (
        echo [flybridge] python not found. Set NEURO_PY to a Python 3.10+ with numba.
        pause
        exit /b 1
    )
    set "NEURO_PY=python"
)

rem Default step rate: 30 Hz = 0.6x biological time. Pass --hz 50 for 1x.
"%NEURO_PY%" -m flybridge.brain_server --port 6007 --hz 30
if errorlevel 1 (
    echo.
    echo [flybridge] exited with error. State is in flybridge\state\
    pause
)
endlocal
