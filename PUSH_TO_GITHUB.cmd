@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

echo ======================================================
echo   TikTok Chest Radar Cloud v9 Free - Push to GitHub
echo ======================================================
echo.
if not exist ".git" (
  echo [LOI] Thu muc nay chua phai la Git clone.
  echo Hay clone repo GitHub hien tai truoc, sau do copy cac file project vao clone.
  echo Vi du: git clone https://github.com/tslaivay2010-max/botttik.git
  pause
  exit /b 1
)

where git >nul 2>&1
if errorlevel 1 (
  echo [LOI] Chua tim thay Git for Windows.
  echo Cai dat: https://git-scm.com/download/win
  pause
  exit /b 1
)

git add .
if errorlevel 1 goto :fail

git diff --cached --quiet
if not errorlevel 1 (
  echo Khong co thay doi moi de commit.
) else (
  git commit -m "TikTok Chest Radar Cloud v9 Free"
  if errorlevel 1 goto :fail
)

echo.
echo Dang push branch main len GitHub...
git push -u origin main
if errorlevel 1 goto :fail

echo.
echo [OK] Da push v9 Free len GitHub.
echo Render Blueprint co the doc render.yaml moi sau khi refresh.
pause
exit /b 0

:fail
echo.
echo [LOI] Git command that bai.
echo Kiem tra remote, quyen Write va dang nhap GitHub.
pause
exit /b 1
