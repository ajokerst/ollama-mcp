@echo off
cd /d "%~dp0"
echo Stopping old ollama-mcp containers...
for /f %%i in ('docker ps -q --filter ancestor=ollama-mcp') do docker stop %%i
echo Building ollama-mcp image...
docker build -t ollama-mcp . > build.log 2>&1
if errorlevel 1 (echo BUILD FAILED >> build.log & echo BUILD FAILED - see build.log) else (echo BUILD OK >> build.log & echo BUILD OK - now quit and reopen Claude)
pause
