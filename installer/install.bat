@echo off
rem Filthy Studios — майстер установки: подвійний клік запускає install.ps1
rem (ExecutionPolicy обходиться лише для цього процесу, системно нічого не міняється)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"
pause
