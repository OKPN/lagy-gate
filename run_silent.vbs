Option Explicit
Dim sh
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "C:\Users\admin1\py\lazy-gate"
sh.Run """C:\Users\admin1\py\lazy-gate\.venv\Scripts\python.exe"" ""C:\Users\admin1\py\lazy-gate\main.py""", 0, False
