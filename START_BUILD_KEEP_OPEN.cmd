@echo off
setlocal
cd /d "%~dp0"
echo ============================================================================
echo Prismwake v0.3.0 RC (HDR Studio) — One-Click Windows Builder (Keep-Open Diagnostic Launcher)
echo ============================================================================
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_windows_oneclick.ps1"
set BUILD_EXIT=%ERRORLEVEL%
echo.
if %BUILD_EXIT% neq 0 (
    echo ============================================================================
    echo [ERROR] Build or verification FAILED with exit code %BUILD_EXIT%.
    echo [ERROR] Full diagnostic log: %~dp0Prismwake-build.log
    echo ============================================================================
    echo.
    pause
    exit /b %BUILD_EXIT%
)
echo ============================================================================
echo [SUCCESS] Build and all verification gates PASSED (exit code 0).
echo [SUCCESS] Standalone EXE: %~dp0dist\Prismwake.exe
echo [SUCCESS] Full build log: %~dp0Prismwake-build.log
echo ============================================================================
echo.
pause
exit /b 0
