@echo off
rem Builds dist\MadDrop\MadDrop.exe and MadDrop-Windows.zip on your own PC (needs Python 3.12 from python.org).
cd /d "%~dp0"
py -3.12 -m pip install --upgrade -r requirements.txt pyinstaller || goto :fail
py -3.12 mod_uploader.py --make-assets assets || goto :fail
py -3.12 make_version_info.py || goto :fail
py -3.12 -m PyInstaller --noconfirm --clean MadDrop.spec || goto :fail
powershell -NoProfile -Command "Compress-Archive -Force -Path dist\MadDrop -DestinationPath MadDrop-Windows.zip" || goto :fail
echo.
echo Done: dist\MadDrop\MadDrop.exe  and  MadDrop-Windows.zip
pause
exit /b 0
:fail
echo.
echo Build failed - see the messages above.
pause
exit /b 1
