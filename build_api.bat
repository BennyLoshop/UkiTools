@echo off
echo ============================================
echo   Nuitka Build: local_api_server.py
echo ============================================

python -m nuitka ^
    --standalone ^
    --onefile ^
    --output-dir=build ^
    --output-filename=local_api_server.exe ^
    --enable-plugin=no-qt ^
    --include-package=requests ^
    --include-package=urllib3 ^
    --include-package=charset_normalizer ^
    --include-package=certifi ^
    --include-package=idna ^
    --include-package=Crypto ^
    --include-package=Crypto.Cipher ^
    --include-package=Crypto.Util ^
    --include-package=flask ^
    --include-package=jinja2 ^
    --include-package=werkzeug ^
    --include-package=click ^
    --include-package=blinker ^
    --include-package=itsdangerous ^
    --remove-output ^
    local_api_server.py

if %errorlevel% equ 0 (
    echo [OK] Done: build\local_api_server.exe
) else (
    echo [FAIL] Build failed, error=%errorlevel%
)
pause
