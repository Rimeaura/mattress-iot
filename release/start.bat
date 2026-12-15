@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "UV_CMD="
call :locate_uv

rem 1) 官方安装脚本
if not defined UV_CMD (
  echo 未找到 uv，正在通过官方脚本自动安装...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
  call :locate_uv
)

rem 2) winget
if not defined UV_CMD (
  echo 官方脚本安装失败，尝试通过 winget 安装...
  winget install --id astral-sh.uv -e --accept-source-agreements --accept-package-agreements --silent
  call :locate_uv
)

rem 3) pip
if not defined UV_CMD (
  echo winget 安装失败，尝试通过 pip 安装...
  call :pip_install
)

if not defined UV_CMD (
  echo [错误] 自动安装 uv 失败，请检查网络后重试，或手动安装：https://docs.astral.sh/uv/
  pause
  exit /b 1
)

echo 正在启动服务（首次运行会自动安装依赖，请稍候）...
echo 启动后请访问：http://127.0.0.1:8000
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 4; Start-Process 'http://127.0.0.1:8000'"

"%UV_CMD%" run fastapi run src/backend/main.py --host 0.0.0.0 --port 8000
pause
exit /b 0

:locate_uv
if defined UV_CMD exit /b 0
where uv >nul 2>nul && set "UV_CMD=uv"
if defined UV_CMD exit /b 0
if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_CMD=%USERPROFILE%\.local\bin\uv.exe"
if defined UV_CMD exit /b 0
if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV_CMD=%USERPROFILE%\.cargo\bin\uv.exe"
if defined UV_CMD exit /b 0
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\uv.exe" set "UV_CMD=%LOCALAPPDATA%\Microsoft\WinGet\Links\uv.exe"
exit /b 0

:pip_install
for %%P in (python py python3) do (
  if not defined UV_CMD (
    %%P -m pip --version >nul 2>nul
    if not errorlevel 1 (
      echo 使用 %%P -m pip 安装 uv...
      %%P -m pip install --user --upgrade uv
      call :locate_uv
    )
  )
)
if defined UV_CMD exit /b 0
for /d %%D in ("%APPDATA%\Python\Python*") do (
  if exist "%%~D\Scripts\uv.exe" set "UV_CMD=%%~D\Scripts\uv.exe"
)
if defined UV_CMD exit /b 0
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python*") do (
  if exist "%%~D\Scripts\uv.exe" set "UV_CMD=%%~D\Scripts\uv.exe"
)
exit /b 0
