@echo off
echo ============================================
echo   Nuitka Build: download_notes_files.py
echo ============================================

python -m nuitka ^
    --standalone ^
    --onefile ^
    --output-dir=build ^
    --output-filename=download_notes_files.exe ^
    --enable-plugin=no-qt ^
    --include-package=requests ^
    --include-package=urllib3 ^
    --include-package=charset_normalizer ^
    --include-package=certifi ^
    --include-package=idna ^
    --remove-output ^
    download_notes_files.py

if %errorlevel% equ 0 (
    echo [OK] Done: build\download_notes_files.exe
) else (
    echo [FAIL] Build failed, error=%errorlevel%
)
pause
