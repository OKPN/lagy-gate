"""lazy-gate watchdog: restart via LazyGateOnce only when the gate process is gone.

Run with pythonw.exe so no console window ever appears on the desktop.
(The previous PowerShell version flashed a window every minute despite
-WindowStyle Hidden.)
"""
import os
import socket
import subprocess
import time

PORTS = (7861, 7862, 7863, 8188, 7860)
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchdog.log")


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [watchdog] {msg}\n"
    try:
        with open(LOG_PATH, "a", encoding="ascii", errors="replace") as f:
            f.write(line)
    except Exception:
        pass


def port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def gate_process_pids() -> list:
    try:
        import psutil
    except Exception:
        return []
    pids = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            cmdline = " ".join(proc.info.get("cmdline") or [])
        except Exception:
            continue
        if name in ("python.exe", "pythonw.exe") and "lazy-gate" in cmdline and ("main.py" in cmdline or "run_gate.pyw" in cmdline):
            pids.append(proc.info["pid"])
    return pids


def main() -> int:
    missing = [p for p in PORTS if not port_listening(p)]
    if not missing:
        return 0
    pids = gate_process_pids()
    if pids:
        # Process exists but a port is missing: it may be starting, or the
        # idle loop will rebind the listener. Do not start a second instance.
        log(f"ports missing ({','.join(map(str, missing))}) but gate process exists (PID {','.join(map(str, pids))}); skipping")
        return 0
    log(f"gate process not found, ports missing ({','.join(map(str, missing))}); starting LazyGateOnce")
    subprocess.run(
        ["schtasks", "/run", "/tn", "LazyGateOnce"],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
