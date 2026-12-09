@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Класс-Пульт: сборка ClassPult.exe ===

where py >nul 2>&1
if errorlevel 1 (
    echo Не найден Python. Установите Python 3.11 или новее с python.org
    echo и отметьте «Add Python to PATH».
    pause
    exit /b 1
)

if not exist .build (
    echo Создаю окружение сборки...
    py -m venv .build || goto :fail
)
call .build\Scripts\activate.bat || goto :fail

echo Ставлю библиотеки...
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt pyinstaller || goto :fail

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

:fail
echo.
echo Сборка не удалась. Смотрите сообщение выше.
pause
exit /b 1
