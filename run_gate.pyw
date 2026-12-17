"""Console-less launcher for lazy-gate (pythonw.exe).

Redirects stdout/stderr to a log file so startup crashes are not lost,
then runs main.py in-process. No console window appears on the desktop.
"""
import os
import runpy
import sys
import traceback

BASE = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)
_log = open(os.path.join(BASE, "gate_console.log"), "a", encoding="utf-8", buffering=1)
sys.stdout = _log
sys.stderr = _log
sys.argv = [os.path.join(BASE, "main.py")]

try:
    runpy.run_path(os.path.join(BASE, "main.py"), run_name="__main__")
except BaseException:
    traceback.print_exc()
    _log.flush()
    raise
