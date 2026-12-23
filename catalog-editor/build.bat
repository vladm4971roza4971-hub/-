@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Установка зависимостей...
python -m pip install --upgrade pyinstaller Pillow tkinterdnd2
echo.
echo Сборка...
python -m PyInstaller --onefile --noconsole --collect-all tkinterdnd2 ^
    --name CatalogEditor catalog_editor.py
echo.
if exist "dist\CatalogEditor.exe" (
    echo Готово: dist\CatalogEditor.exe
) else (
    echo Сборка не удалась, посмотрите ошибки выше.
)
pause
