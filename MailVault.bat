@echo off
rem Double-click to start MailVault.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-mailvault.ps1" %*
