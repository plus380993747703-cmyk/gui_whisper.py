@echo off
title Whisper GUI Launcher

REM ==== Автоматическое определение пути к проекту ====
set SCRIPT_DIR=%~dp0
set SCRIPT_PATH=%SCRIPT_DIR%gui_whisper.py
set VENV_DIR=%SCRIPT_DIR%venv

echo.
echo ================================================
echo         Whisper GUI — запуск приложения
echo ================================================

REM ==== Проверка Python ====
echo Проверка Python...
where python >nul 2>&1
if errorlevel 1 (
    echo.
    echo Ошибка: Python не найден в PATH.
    echo Установите Python 3.10+ и включите "Add to PATH".
    echo.
    pause
    exit /b
)

REM ==== Проверка VENV ====
if exist "%VENV_DIR%\Scripts\python.exe" (
    echo Найдено виртуальное окружение.
) else (
    echo Создаю виртуальное окружение...
    python -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo Ошибка создания окружения.
        pause
        exit /b
    )
)

REM ==== Активация VENV ====
echo Активация окружения...
call "%VENV_DIR%\Scripts\activate.bat"

REM ==== Обновление pip ====
echo Обновление pip...
python -m pip install --upgrade pip

REM ==== Установка зависимостей ====
echo Установка зависимостей...
pip install -r "%SCRIPT_DIR%requirements.txt"

REM ==== Проверка FFmpeg ====
where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo.
    echo ВНИМАНИЕ: ffmpeg не найден.
    echo pydub и whisper могут не работать без него.
    echo Установите FFmpeg вручную:
    echo https://www.gyan.dev/ffmpeg/builds/
    echo И добавьте ffmpeg\bin в PATH.
    echo.
)

REM ==== Запуск скрипта ====
echo Запуск gui_whisper.py...
python "%SCRIPT_PATH%"

echo.
echo ================================================
echo           Работа завершена.
echo ================================================
pause
