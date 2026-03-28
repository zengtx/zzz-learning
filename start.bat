@echo off
chcp 65001 >nul 2>&1
title Little K - AI Knowledge Assistant

echo ==================================================
echo   Little K - AI Knowledge Assistant
echo   Starting server...
echo ==================================================
echo.

cd /d "%~dp0"
python server.py

pause
