@echo off
"%~dp0uv.exe" run --no-config --no-project --managed-python --python 3.12 "%~dp0install_localsrt.py" --portable %*
if errorlevel 1 (
  echo.
  echo Local SRT portable setup did not finish successfully.
  pause
  exit /b 1
)
pause
