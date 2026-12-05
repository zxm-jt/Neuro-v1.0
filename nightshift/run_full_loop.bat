@echo off
cd /d %~dp0..
if "%~1"=="" (
  python -m nightshift.run_full_loop --auto
) else (
  python -m nightshift.run_full_loop --topic "%~1"
)
echo.
echo === 日报: nightshift\reports\ ===
pause