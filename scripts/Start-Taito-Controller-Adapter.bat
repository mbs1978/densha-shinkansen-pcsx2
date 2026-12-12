@echo off
setlocal
set PROJECT_DIR=%~dp0..
set PYTHONPATH=%PROJECT_DIR%\src
python -m densha_shinkansen gui -v
if errorlevel 1 pause
