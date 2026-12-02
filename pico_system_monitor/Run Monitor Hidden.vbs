Set shell = CreateObject("WScript.Shell")
shell.Run "cmd.exe /c cd /d ""E:\projects\Arduino\pico_system_monitor"" && ""E:\projects\Arduino\pico_system_monitor\.venv\Scripts\python.exe"" monitor.py", 0, False
