@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Класс-Пульт: сборка ClassPult.exe ===
echo exe будет 32-битным: идёт на 32- и 64-битной Windows 7, 8, 8.1, 10, 11.
echo.

where py >nul 2>&1
if errorlevel 1 goto :nopy

py -3.8-32 -c "import sys" >nul 2>&1
if errorlevel 1 goto :no38

if not exist .build (
    echo Создаю окружение сборки...
    py -3.8-32 -m venv .build || goto :fail
)
call .build\Scripts\activate.bat || goto :fail

echo Ставлю библиотеки...
python -m pip install --upgrade "pip==24.0" >nul
python -m pip install -r requirements.txt || goto :fail

echo Собираю один файл...
python -m PyInstaller --noconfirm --clean --onefile --noconsole ^
    --name ClassPult --paths . main.py || goto :fail

echo.
echo Готово: dist\ClassPult.exe
echo Запуск: ClassPult.exe            — спросит «учитель или ученик»
echo         ClassPult.exe teacher    — сразу панель учителя
echo         ClassPult.exe agent      — сразу агент ученика
echo         ClassPult.exe agent --setup — заново настроить ПК
pause
exit /b 0

:nopy
echo Не найден Python. Установите Python 3.8.10 (32-bit) с python.org
echo и отметьте «Add Python to PATH».
pause
exit /b 1

:no38
echo Не найден Python 3.8 (32-bit).
echo Скачайте «Windows installer (32-bit)» версии 3.8.10 с python.org
echo и поставьте его рядом с другими версиями Python.
echo На Windows 7 нужен пакет обновления KB2533623 или KB3063858.
pause
exit /b 1

:fail
echo.
echo Сборка не удалась. Смотрите сообщение выше.
pause
exit /b 1
