@echo off
REM ------------------------------------------------------------------
REM  Builds NMSLocationLogger.exe (single file, no Python needed to run)
REM  Requires Python 3.8+ installed on the build machine.
REM  Put AGTicon.png in this folder first so it is copied next to the exe.
REM ------------------------------------------------------------------
setlocal

echo Installing PyInstaller (if needed)...
python -m pip install --upgrade pyinstaller || goto :error

echo Installing Pillow (optional - gives the window icon smooth scaling)...
python -m pip install --upgrade pillow || echo Pillow not installed - the icon will use basic scaling.

echo Building...
python -m PyInstaller --onefile --console ^
    --name NMSLocationLogger ^
    nms_location_logger.py || goto :error

echo Copying the icon next to the exe...
if exist AGTicon.png (
    copy /Y AGTicon.png dist\AGTicon.png
) else (
    echo WARNING: AGTicon.png not found here - the window will show without an icon.
)

echo.
echo Done. Your app is in:  dist\NMSLocationLogger.exe
echo No config file is shipped: on first run the app shows a window that
echo creates config.ini next to the exe.
goto :eof

:error
echo.
echo BUILD FAILED.
exit /b 1
