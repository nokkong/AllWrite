@echo off
cd /d "%~dp0"
set PYTHONUTF8=1
echo ==========================================
echo   AllWrite v1.0.0 Portable EXE Builder
echo ==========================================
python build_exe.py
if errorlevel 1 (
    echo.
    echo [ERROR] Build failed. See messages above.
    pause
    exit /b 1
)
echo.
echo [DONE] Output: dist\AllWrite-1.0.0.exe
pause
