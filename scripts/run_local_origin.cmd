@echo off
setlocal
cd /d "%~dp0.."
set PYTHONUNBUFFERED=1
if not defined GIT_COMMIT (
  for /f "delims=" %%i in ('git -C "%~dp0.." rev-parse --short HEAD 2^>nul') do set "GIT_COMMIT=%%i"
)
if not defined GIT_COMMIT set GIT_COMMIT=unknown
if not defined HOST set HOST=127.0.0.1
if not defined PORT set PORT=5000
if not defined WAITRESS_THREADS set WAITRESS_THREADS=8
if not defined PYTHON_EXE set PYTHON_EXE=C:\Users\fil\AppData\Local\Programs\Python\Python311\python.exe
if not exist "%~dp0..\logs" mkdir "%~dp0..\logs"
"%PYTHON_EXE%" serve.py >> "%~dp0..\logs\local-origin.out.log" 2>> "%~dp0..\logs\local-origin.err.log"
