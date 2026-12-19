@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Создаю виртуальное окружение .venv ...
    python -m venv .venv >nul 2>&1
    if errorlevel 1 (
        echo       Python не найден в PATH, пробую launcher "py -3" ...
        py -3 -m venv .venv
        if errorlevel 1 goto :venv_error
    )
)

set "PY=.venv\Scripts\python.exe"

echo [2/3] Проверяю зависимости ...
"%PY%" -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 goto :pip_error

echo [3/3] Запускаю ChetaAgent ...
echo Для остановки нажмите Ctrl+C.
"%PY%" bot.py %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo Бот завершился с кодом %EXIT_CODE%. Проверьте сообщения выше.
    pause
)
exit /b %EXIT_CODE%

:venv_error
echo.
echo Не удалось создать виртуальное окружение. Установите Python 3.10+ и добавьте его в PATH.
pause
exit /b 1

:pip_error
echo.
echo Не удалось установить зависимости. Проверьте интернет и файл requirements.txt.
pause
exit /b 1
