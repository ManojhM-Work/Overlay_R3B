@echo off
title Expleo BE Simulator
color 0A
cls

echo.
echo  =============================================================
echo     E X P L E O   B E   S I M U L A T O R   C E N T E R
echo  =============================================================
echo.
echo   [+] Protocol  : HTTPS / TLS 1.3
echo   [+] Security  : RS256 Detached JWS Headers
echo   [+] Status    : Spawning Desktop App UI...
echo.
echo  =============================================================
echo.

python app_gui.py

echo.
echo  =============================================================
echo   [+] Simulator Process Ended.
echo  =============================================================
pause
