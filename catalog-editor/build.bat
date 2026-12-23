@echo off
cd /d "%~dp0"

python --version >nul 2>&1
if errorlevel 1 (
    echo Python not found.
    echo Install Python 3.10+ from https://www.python.org/downloads/
    echo and keep the checkbox "Add python.exe to PATH" checked.
    pause
    exit /b 1
)

echo Installing dependencies...
python -m pip install --upgrade pyinstaller Pillow tkinterdnd2
echo.
echo Building CatalogEditor.exe, please wait...
python -m PyInstaller --onefile --noconsole --collect-all tkinterdnd2 --name CatalogEditor catalog_editor.py
echo.
if exist "dist\CatalogEditor.exe" (
    echo DONE: dist\CatalogEditor.exe
) else (
    echo BUILD FAILED - see errors above.
)
pause
