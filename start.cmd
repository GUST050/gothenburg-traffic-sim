@echo off
setlocal
if /i "%~1"=="--help" goto help

pushd "%~dp0" || exit /b 1
call docker --version >nul 2>&1
if errorlevel 1 (
    echo Docker is required. Install and start Docker Desktop, then run this script again. >&2
    goto setup_failed
)
call docker info >nul 2>&1
if errorlevel 1 (
    echo Docker is unavailable. Start Docker Desktop and wait for its engine to be ready. >&2
    goto setup_failed
)

echo Starting Gothenburg Traffic Simulation. The first build may take a few minutes.
echo When the server is ready, open http://localhost:8000 and select Stresstesta trafik.
echo Press Ctrl+C to stop the server.
call docker compose -f compose.yaml up --build --no-recreate traffic-sim
set "result=%errorlevel%"
popd
if not "%result%"=="0" pause
exit /b %result%

:setup_failed
popd
pause
exit /b 1

:help
echo Usage: start.cmd
echo Start the local simulator using Docker Desktop and open http://localhost:8000.
exit /b 0
