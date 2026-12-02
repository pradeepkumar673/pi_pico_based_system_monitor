Set shell = CreateObject("WScript.Shell")
shell.Run "cmd.exe /c cd /d ""D:\projects\Arduino\pico_system_monitor"" && python monitor.py", 0, False
