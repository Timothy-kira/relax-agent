@echo off
setlocal DisableDelayedExpansion
where python >nul 2>&1
if errorlevel 1 goto launcher
python -B "%~dp0..\mcp\relax_agent.py" %*
exit /b %ERRORLEVEL%
:launcher
py -3 -B "%~dp0..\mcp\relax_agent.py" %*
exit /b %ERRORLEVEL%
