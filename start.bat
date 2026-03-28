@echo off
chcp 65001 >nul 2>&1
title ZZZ - AI Personal Assistant

echo ==================================================
echo   ZZZ - AI Personal Assistant
echo   Starting server...
echo ==================================================
echo.

cd /d "%~dp0"
python server.py

pause
