@echo off
cd /d "%~dp0"
echo Open http://127.0.0.1:8047/health in your browser. Press Ctrl+C here to stop.
hashsearch.exe site.db 127.0.0.1 8047
if errorlevel 1 pause
