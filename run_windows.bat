@echo off
rem Run MadDrop from the source files (needs Python 3.12). The built MadDrop.exe does not need this.
cd /d "%~dp0"
py -3.12 -m pip install -q -r requirements.txt
start "" pyw -3.12 mod_uploader.py
