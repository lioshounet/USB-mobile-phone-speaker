@echo off
chcp 65001 >nul
cd /d "%~dp0"
set ADB_LIBUSB=0
echo 正在启动电脑到手机低延迟音频服务...
python server.py
pause

