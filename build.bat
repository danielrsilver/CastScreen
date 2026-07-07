@echo off
setlocal
REM ============================================================
REM  CastScreen - build a standalone Windows .exe
REM  Put this next to cast_screen.py and double-click it.
REM
REM  If ffmpeg.exe is found, it is embedded so the resulting
REM  .exe runs on ANY Windows PC with nothing else installed.
REM ============================================================

REM --- locate ffmpeg: next to this script first, then PATH ---
set "FFMPEG_PATH="
if exist "%~dp0ffmpeg.exe" set "FFMPEG_PATH=%~dp0ffmpeg.exe"
if not defined FFMPEG_PATH for /f "delims=" %%i in ('where ffmpeg 2^>nul') do if not defined FFMPEG_PATH set "FFMPEG_PATH=%%i"

echo [1/3] Removing the obsolete "typing" backport if present...
python -m pip uninstall -y typing >nul 2>&1

echo [2/3] Ensuring PyInstaller is installed...
python -m pip install --quiet --upgrade pyinstaller

echo [3/3] Building CastScreen.exe ...
echo.
if defined FFMPEG_PATH goto :with
goto :without

:with
echo Embedding FFmpeg from "%FFMPEG_PATH%"  ^-- exe will be fully portable.
pyinstaller --onefile --noconsole --clean --name CastScreen --add-binary "%FFMPEG_PATH%;." --collect-all pychromecast --collect-all zeroconf --collect-all casttube cast_screen.py
goto :done

:without
echo FFmpeg NOT found - building without it. The target PC will need FFmpeg on PATH.
pyinstaller --onefile --noconsole --clean --name CastScreen --collect-all pychromecast --collect-all zeroconf --collect-all casttube cast_screen.py
goto :done

:done
echo.
if exist "dist\CastScreen.exe" (
  echo ============================================================
  echo  Done:  dist\CastScreen.exe
  if defined FFMPEG_PATH echo  Fully portable - copy that one file to any Windows PC.
  if not defined FFMPEG_PATH echo  Remember: the target PC also needs FFmpeg installed.
  echo ============================================================
) else (
  echo Build failed - scroll up for the error.
)
echo.
pause
