@echo off
setlocal DisableDelayedExpansion
set "EXPIM_ACTION=%~1"
set "EXPIM_OPTION=%~2"
set "PYTHONUTF8=1"
set "PYLAUNCHER_ALLOW_INSTALL="
set "VERSION_CHECK=import sys; sys.exit(not ((3,11) <= sys.version_info[:2] < (3,15)))"
if not exist "logs\." mkdir "logs" 2>nul
if not exist "logs\." (
    echo Не удаётся записать файлы в папку проекта. Распакуйте архив в папку, доступную для записи.
    exit /b 1
)
echo Проверка окружения...
call :open_bootlog
call :find_python
if defined EXPIM_PYTHON goto invoke
if /i "%EXPIM_ACTION%"=="stop" (
    if not exist ".launch\instance.json" (
        echo У этой папки нет запущенного экземпляра EXPIM.
        exit /b 0
    )
    echo Для проверки запущенного экземпляра нужен Python 3.11–3.14.
    goto python_help
)
echo Подходящий Python не найден. Для EXPIM нужен Python 3.11–3.14.
echo [%DATE% %TIME%] Compatible Python was not found.>>"%BOOTLOG%"
"%SystemRoot%\System32\where.exe" winget >nul 2>&1
if errorlevel 1 (
    echo WinGet не найден. Доступна ручная установка с официального сайта.
    goto python_help
)
echo Установить Python 3.12 для текущего пользователя через WinGet? Введите Y или N.
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -Command "if ([Console]::ReadLine() -match '^(y|yes|д|да)$') {exit 0}; exit 1"
if errorlevel 1 (
    echo Установка не подтверждена. Изменений в системе нет.
    goto python_help
)
echo Установка Python. Если Windows покажет запрос установщика, проверьте издателя перед подтверждением.
call winget install --id Python.Python.3.12 --exact --source winget --scope user --log "%CD%\logs\winget-python.log"
if errorlevel 1 (
    echo [%DATE% %TIME%] WinGet Python installation failed.>>"%BOOTLOG%"
    echo WinGet не завершил установку. Проверьте интернет и %BOOTLOG%.
    goto python_help
)
rem Add the expected official per-user installation directories to this session.
set "PATH=%LOCALAPPDATA%\Programs\Python\Python312;%LOCALAPPDATA%\Programs\Python\Python312\Scripts;%LOCALAPPDATA%\Programs\Python\Launcher;%PATH%"
call :find_python
if defined EXPIM_PYTHON goto invoke
echo Python после установки не найден. Закройте это окно и повторите запуск.

:python_help
echo Скачайте Python 3.12 с https://www.python.org/downloads/windows/
echo При установке включите добавление Python в PATH или установку Python Launcher.
echo Технические сведения: %BOOTLOG% и logs\winget-python.log
exit /b 1

:invoke
if defined EXPIM_PY_TAG (
    "%EXPIM_PYTHON%" %EXPIM_PY_TAG% -m launcher.main %EXPIM_ACTION% %EXPIM_OPTION%
) else (
    "%EXPIM_PYTHON%" -m launcher.main %EXPIM_ACTION% %EXPIM_OPTION%
)
exit /b %ERRORLEVEL%

:open_bootlog
set "BOOTDIR=logs\boot-%RANDOM%-%RANDOM%"
mkdir "%BOOTDIR%" 2>nul
if errorlevel 1 (
    if exist "%BOOTDIR%\." goto open_bootlog
    set "BOOTLOG=NUL"
    exit /b 0
)
set "BOOTLOG=%BOOTDIR%\bootstrap.log"
exit /b 0

:find_python
set "EXPIM_PYTHON="
set "EXPIM_PY_TAG="
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "%VERSION_CHECK%" >>"%BOOTLOG%" 2>&1
    if not errorlevel 1 (
        set "EXPIM_PYTHON=.venv\Scripts\python.exe"
        exit /b 0
    )
)
"%SystemRoot%\System32\where.exe" py.exe >nul 2>&1
if errorlevel 1 goto python_on_path
if "%BOOTLOG%"=="NUL" goto python_on_path
py.exe -0 >"%BOOTLOG%.versions" 2>&1
if errorlevel 1 goto python_on_path
for %%V in (3.14 3.13 3.12 3.11) do (
    "%SystemRoot%\System32\findstr.exe" /L /C:"%%V" "%BOOTLOG%.versions" >nul
    if not errorlevel 1 (
        py.exe -%%V -c "%VERSION_CHECK%" >>"%BOOTLOG%" 2>&1
        if not errorlevel 1 (
            set "EXPIM_PYTHON=py.exe"
            set "EXPIM_PY_TAG=-%%V"
            exit /b 0
        )
    )
)
:python_on_path
for /f "delims=" %%P in ('%SystemRoot%\System32\where.exe python.exe 2^>nul') do (
    if /i not "%%~dpP"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" (
        "%%~fP" -c "%VERSION_CHECK%" >>"%BOOTLOG%" 2>&1
        if not errorlevel 1 (
            set "EXPIM_PYTHON=%%~fP"
            exit /b 0
        )
    )
)
exit /b 0
