@echo off
REM ------------------------------------------------------------------
REM  Builds NMSLocationLogger.exe (single file, no Python needed to run)
REM  Requires Python 3.8+ installed on the build machine.
REM ------------------------------------------------------------------
setlocal

echo Installing PyInstaller (if needed)...
python -m pip install --upgrade pyinstaller || goto :error

echo Building...
python -m PyInstaller --onefile --console ^
    --name NMSLocationLogger ^
    nms_location_logger.py || goto :error

echo Copying config next to the exe...
if not exist "dist\config.ini" copy /Y config.ini dist\config.ini

echo.
echo Done. Your app is in:  dist\NMSLocationLogger.exe
echo Edit dist\config.ini before running it.
goto :eof

:error
echo.
echo BUILD FAILED.
exit /b 1
