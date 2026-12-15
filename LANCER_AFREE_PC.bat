@echo off
cd /d "%~dp0"
if exist "%~dp0dist\AFree_Bot_PC.exe" (
  start "" "%~dp0dist\AFree_Bot_PC.exe"
) else if exist "%~dp0dist\AFree_Bot_PC\AFree_Bot_PC.exe" (
  start "" "%~dp0dist\AFree_Bot_PC\AFree_Bot_PC.exe"
) else (
  python afree_bot\web_app.py
)
