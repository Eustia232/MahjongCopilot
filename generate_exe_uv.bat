@echo off
setlocal

cd /d "%~dp0"

set PLAYWRIGHT_BROWSERS_PATH=0
uv sync
if errorlevel 1 (
    echo uv sync encountered an error.
    exit /b 1
)

uv run playwright install chromium
if errorlevel 1 (
    echo playwright install encountered an error.
    exit /b 1
)

if exist dist rmdir /s /q dist
if exist build\pyi rmdir /s /q build\pyi
if not exist build\pyi mkdir build\pyi

rem Use an ignored spec/work directory so the tracked MahjongCopilot.spec is not overwritten.
uv run pyinstaller --windowed --noconfirm --clean --name=MahjongCopilot --icon "%CD%\resources\icon.ico" --add-data "%CD%\gui\web;gui\web" --specpath "%CD%\build\pyi" --workpath "%CD%\build\pyi\work" --distpath "%CD%\dist" "%CD%\main.py"
if errorlevel 1 (
    echo PyInstaller encountered an error.
    exit /b 1
)

robocopy resources dist\MahjongCopilot\resources /E >nul
robocopy liqi_proto dist\MahjongCopilot\liqi_proto /E >nul
robocopy proxinject dist\MahjongCopilot\proxinject /E >nul
robocopy libriichi3p dist\MahjongCopilot\libriichi3p /E >nul
if not exist dist\MahjongCopilot\models mkdir dist\MahjongCopilot\models
if not exist dist\MahjongCopilot\chrome_ext mkdir dist\MahjongCopilot\chrome_ext
copy /y version dist\MahjongCopilot\version >nul
robocopy .venv\Lib\site-packages\playwright\driver\package\.local-browsers dist\MahjongCopilot\_internal\playwright\driver\package\.local-browsers /E >nul

if exist "C:\Program Files\7-Zip\7z.exe" (
    pushd dist
    "C:\Program Files\7-Zip\7z.exe" a -t7z MahjongCopilot.windows.7z MahjongCopilot
    popd
)

echo Build complete: dist\MahjongCopilot\MahjongCopilot.exe
endlocal
