@echo off
rem Тестовый запуск без отправки: сводка сохранится в last_digest.txt, Telegram не тронется.
chcp 65001 >nul
cd /d "%~dp0"
python digest.py --no-send
echo.
pause
