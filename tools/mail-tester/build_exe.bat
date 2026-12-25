@echo off
REM Build single-file Windows GUI executable (run on Windows with PyInstaller installed).
pyinstaller --onefile --noconsole --name mail_tester mail_tester.py
exit /b %ERRORLEVEL%