@echo off
cd /d %~dp0..
python -m nightshift.orchestrator run --task nightshift\tasks\2026-12-04.json