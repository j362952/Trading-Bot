@echo off
cd /d "%~dp0"

where uv >nul 2>nul
if errorlevel 1 (
    echo Das Programm "uv" fehlt. Bitte einmal in PowerShell ausfuehren:
    echo.
    echo     winget install --id=astral-sh.uv -e --source winget
    echo.
    echo Danach PowerShell und dieses Fenster schliessen und neu starten.
    pause
    exit /b 1
)

echo Pruefe Abhaengigkeiten, der erste Start dauert einige Minuten ...
uv sync
if errorlevel 1 (
    echo.
    echo FEHLER beim Installieren, siehe Meldung oben.
    pause
    exit /b 1
)

echo Starte TradingBot-GUI ...
uv run bot_gui.py 2> start_gui_error.log
if errorlevel 1 (
    echo.
    echo FEHLER beim Start, Details in start_gui_error.log:
    echo ------------------------------------------------------
    type start_gui_error.log
    echo ------------------------------------------------------
)
pause
