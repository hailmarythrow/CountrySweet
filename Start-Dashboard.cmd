@echo off
cd /d "%~dp0"
if not exist ".venv312\Scripts\python.exe" (
    echo The dashboard Python environment is missing. Ask Codex to set it up again.
    pause
    exit /b 1
)
echo Opening Country Sweet Produce at http://127.0.0.1:8501
echo Keep this window open while using the dashboard. Press Ctrl+C to stop it.

rem Optional local-only Firebase authentication settings. This file lives under
rem .csub-local\ (ignored by Git) so local login survives launcher restarts
rem without placing Web App settings or feature flags in the repository.
if exist ".csub-local\firebase-auth.env.cmd" call ".csub-local\firebase-auth.env.cmd"

rem Shared Firebase snapshots are protected during local previews as well as
rem normal launcher runs. Keep an explicitly supplied value untouched so a
rem developer can still diagnose a deliberately disabled local mode.
if not defined BAKO_FIREBASE_AUTH_REQUIRED set "BAKO_FIREBASE_AUTH_REQUIRED=true"

rem Development-only Firebase snapshot persistence. This uses the separate
rem bako_sweet_dev namespace and does not store workbook binaries.
if not defined BAKO_DEV_FIRESTORE_SNAPSHOTS set "BAKO_DEV_FIRESTORE_SNAPSHOTS=true"
if not defined BAKO_DEV_FIRESTORE_SNAPSHOT_NAMESPACE set "BAKO_DEV_FIRESTORE_SNAPSHOT_NAMESPACE=bako_sweet_dev"

rem The Codex/desktop environment may provide a local HTTP proxy that cannot
rem carry Google's Firestore gRPC traffic. Keep the proxy for other services,
rem but route Firebase/Google APIs directly so persistence cannot stall the UI.
if defined NO_PROXY (
    set "NO_PROXY=%NO_PROXY%,googleapis.com,.googleapis.com,firestore.googleapis.com,oauth2.googleapis.com"
) else (
    set "NO_PROXY=localhost,127.0.0.1,::1,googleapis.com,.googleapis.com,firestore.googleapis.com,oauth2.googleapis.com"
)
rem If the dashboard is already healthy, reuse it instead of starting a
rem second Streamlit process that would fail on the occupied port.
".venv312\Scripts\python.exe" -c "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=2).read().strip() == b'ok'" >nul 2>&1
if not errorlevel 1 (
    start "" "http://127.0.0.1:8501"
    exit /b 0
)

".venv312\Scripts\python.exe" -m streamlit run app.py --server.address 127.0.0.1 --server.port 8501 --server.headless false --browser.gatherUsageStats false
pause
