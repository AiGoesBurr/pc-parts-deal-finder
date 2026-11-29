@echo off
setlocal
cd /d "%~dp0.."
python scripts\watch_newegg_downloads.py
endlocal
