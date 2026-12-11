@echo off
title Darts Toernooi Server
echo ===================================================
echo   Pro Darts Toernooisoftware wordt opgestart...
echo ===================================================
echo.
echo [1/3] Controleren en installeren van bibliotheken...
pip install fastapi uvicorn websockets --quiet

echo [2/3] Browser openen op het hoofdscherm...
start http://localhost:8000

echo [3/3] Server starten! Sluit dit zwarte venster NIET af tijdens het toernooi.
echo.
python app.py
pause