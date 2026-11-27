@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

echo ======================================================
echo   TikTok Chest Radar Cloud - Push to GitHub
echo ======================================================
echo.
where git >nul 2>&1
if errorlevel 1 (
  echo [LOI] Chua tim thay Git. Cai Git for Windows roi mo lai CMD.
  echo https://git-scm.com/download/win
  pause
  exit /b 1
)

set "REPO_URL="
echo Tao mot repository GitHub rong truoc, sau do dan URL vao day.
set /p "REPO_URL=GitHub repository URL: "
if not defined REPO_URL (
  echo [LOI] Ban chua nhap URL repository.
  pause
  exit /b 1
)

if not exist ".git" (
  git init
  if errorlevel 1 goto :fail
)

git add .
if errorlevel 1 goto :fail

git diff --cached --quiet
if not errorlevel 1 (
  echo Khong co thay doi moi de commit.
) else (
  git commit -m "TikTok Chest Radar Cloud v8"
  if errorlevel 1 goto :fail
)

git branch -M main
if errorlevel 1 goto :fail

git remote get-url origin >nul 2>&1
if errorlevel 1 (
  git remote add origin "%REPO_URL%"
) else (
  git remote set-url origin "%REPO_URL%"
)
if errorlevel 1 goto :fail

echo.
echo Dang push len GitHub...
git push -u origin main
if errorlevel 1 goto :fail

echo.
echo [OK] Da push project len GitHub.
echo Ban co the ket noi repository nay voi Render.
pause
exit /b 0

:fail
echo.
echo [LOI] Git command that bai.
echo Kiem tra URL repo, dang nhap GitHub va branch main.
echo Neu repo GitHub da co commit README, hay clone repo truoc roi copy project vao clone.
pause
exit /b 1
