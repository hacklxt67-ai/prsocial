@echo off
setlocal EnableExtensions
title Build AFree Boost Pro PC (Single EXE)

set "PROJECT_DIR=%~dp0"
set "DIST_DIR=%PROJECT_DIR%dist"
set "BUILD_DIR=%PROJECT_DIR%build\pyinstaller-afree"
set "BUILD_PYTHON=%PROJECT_DIR%build_venv\Scripts\python.exe"
set "TEMP=E:\Temp"
set "TMP=E:\Temp"

cd /d "%PROJECT_DIR%"
echo Building AFree Boost Pro PC single standalone EXE...

taskkill /F /IM AFree_Bot_PC.exe >nul 2>&1 || ver >nul

if exist "%DIST_DIR%\AFree_Bot_PC" rmdir /S /Q "%DIST_DIR%\AFree_Bot_PC"
if exist "%DIST_DIR%\AFree_Bot_PC.exe" del /F /Q "%DIST_DIR%\AFree_Bot_PC.exe"
if not exist "%BUILD_PYTHON%" (
  echo [ERREUR] build_venv introuvable: %BUILD_PYTHON%
  exit /b 1
)

"%BUILD_PYTHON%" -c "from PIL import Image; im=Image.open(r'afree_bot\web_ui\logo.png').convert('RGBA'); im.save(r'afree_bot\afree-bot.ico',format='ICO',sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])"
if errorlevel 1 exit /b 1

"%BUILD_PYTHON%" -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "AFree_Bot_PC" ^
  --distpath "%DIST_DIR%" ^
  --workpath "%BUILD_DIR%\app" ^
  --paths "%PROJECT_DIR%." ^
  --paths "%PROJECT_DIR%afree_bot" ^
  --paths "%PROJECT_DIR%pc_bot" ^
  --icon "afree_bot\afree-bot.ico" ^
  --add-data "afree_bot\web_ui;afree_bot\web_ui" ^
  --collect-all webview ^
  --collect-all pythonnet ^
  --collect-all clr_loader ^
  --hidden-import webview ^
  --hidden-import uvicorn.logging ^
  --hidden-import uvicorn.loops.auto ^
  --hidden-import uvicorn.protocols.http.auto ^
  --hidden-import uvicorn.protocols.http.h11_impl ^
  --hidden-import uvicorn.protocols.websockets.auto ^
  --hidden-import uvicorn.protocols.websockets.websockets_impl ^
  --hidden-import uvicorn.lifespan.on ^
  --hidden-import afree_bot.afree_api ^
  --hidden-import afree_bot.afree_engine ^
  --hidden-import afree_bot.device_proof ^
  --hidden-import afree_bot.instaddr_client ^
  --hidden-import pc_bot.license_manager ^
  --exclude-module cv2 ^
  --exclude-module numpy ^
  --exclude-module selenium ^
  afree_bot\web_app.py
if errorlevel 1 exit /b 1

echo [OK] Single EXE ready: %DIST_DIR%\AFree_Bot_PC.exe
