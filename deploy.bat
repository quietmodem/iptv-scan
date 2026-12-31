@echo off
REM ============================================================
REM IPTV 扫源工具 · 一键部署脚本（Windows）
REM   用法：deploy.bat            首次部署
REM         deploy.bat update     更新代码
REM         deploy.bat status     查看状态
REM         deploy.bat stop       停止
REM ============================================================
setlocal
cd /d "%~dp0"
set ACTION=%1
if "%ACTION%"=="" set ACTION=install

where docker >nul 2>nul
if errorlevel 1 (
  echo [错误] 未检测到 docker，请先安装 Docker Desktop。
  exit /b 1
)

docker compose version >nul 2>nul
if errorlevel 1 (
  set DC=docker-compose
) else (
  set DC=docker compose
)

if /i "%ACTION%"=="install" goto install
if /i "%ACTION%"=="update"  goto update
if /i "%ACTION%"=="status"  goto status
if /i "%ACTION%"=="stop"    goto stop
if /i "%ACTION%"=="down"    goto down
if /i "%ACTION%"=="logs"    goto logs
echo 未知动作：%ACTION%
echo 可用：install ^| update ^| status ^| stop ^| down ^| logs
exit /b 1

:prepare
for %%d in (runtime\data runtime\source runtime\output runtime\backup runtime\baseline) do (
  if not exist "%%d" mkdir "%%d"
)
exit /b 0

:install
call :prepare
echo [信息] 开始构建镜像（首次较慢，请耐心等待）...
%DC% up -d --build
echo.
echo [成功] 部署完成！
echo   后台管理：http://^<你的IP^>:8912/
echo   订阅地址：http://^<你的IP^>:8912/multicast.m3u
goto :eof

:update
echo [信息] 重新构建并重启...
%DC% up -d --build
echo [成功] 更新完成！
goto :eof

:status
%DC% ps
goto :eof

:stop
%DC% stop
echo [成功] 已停止。
goto :eof

:down
%DC% down
echo [成功] 容器已移除（数据保留）。
goto :eof

:logs
%DC% logs -f --tail=200
goto :eof
