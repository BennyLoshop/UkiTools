@echo off
echo ============================================
echo   Nuitka Build: fetch_notes_offline.py
echo ============================================

python -m nuitka ^
    --standalone ^
    --onefile ^
    --output-dir=build ^
    --output-filename=fetch_notes_offline.exe ^
    --enable-plugin=no-qt ^
    --include-package=requests ^
    --include-package=urllib3 ^
    --include-package=charset_normalizer ^
    --include-package=certifi ^
    --include-package=idna ^
    --include-package=Crypto ^
    --include-package=Crypto.Cipher ^
    --include-package=Crypto.Util ^
    --remove-output ^
    fetch_notes_offline.py

if %errorlevel% equ 0 (
    echo [OK] Done: build\fetch_notes_offline.exe
) else (
    echo [FAIL] Build failed, error=%errorlevel%
)
pause
