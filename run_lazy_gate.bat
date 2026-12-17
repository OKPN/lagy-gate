@echo off
cd /d %~dp0
title lazy-gate (Windows Scale-to-Zero Gateway)

echo ========================================================
echo   lazy-gate: Windows Native Scale-to-Zero Gateway
echo ========================================================
echo.

"C:\Users\admin1\py\lazy-gate\.venv\Scripts\python.exe" main.py

if errorlevel 1 (
    echo.
    echo [ERROR] lazy-gate Ç™àŸèÌèIóπÇµÇ‹ÇµÇΩÅB
    pause
)
