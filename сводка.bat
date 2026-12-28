@echo off
rem Ручной запуск новостной сводки: генерация через харнес из settings.json и отправка в Telegram.
chcp 65001 >nul
cd /d "%~dp0"
python digest.py
echo.
pause
