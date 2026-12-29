"""Windows VPS supervisor for the SIM-only ApexPump package.

Keeps one engine, one watchdog, and one tunnel. Stops only processes whose
command line belongs to this package folder.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
DATA = ROOT / ".data"
PORT = int(os.environ.get("PORT", "8083") or 8083)
HEALTH = f"http://127.0.0.1:{PORT}/api/health"
LOG_CAP = 2_000_000
TUNNEL_RE = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", re.I)
TASK_NAME = "ApexPumpSIM"
HEALTH_FAIL_SEC = 180.0
SCAN_EVERY_SEC = 300.0


def _data() -> Path:
    DATA.mkdir(parents=True, exist_ok=True)
    return DATA


def rotate_log(path: Path, cap: int = LOG_CAP) -> None:
    try:
        if path.exists() and path.stat().st_size > cap:
            bak = path.with_suffix(path.suffix + ".1")
            if bak.exists():
                bak.unlink()
            path.replace(bak)
    except OSError:
        pass


def parse_tunnel_url(text: str) -> str:
    found = TUNNEL_RE.findall(text or "")
    return found[-1] if found else ""


def process_command(pid: int) -> str:
    if pid <= 0:
        return ""
    if sys.platform == "win32":
        try:
            out = subprocess.check_output(
                [
                    "powershell", "-NoProfile", "-Command",
                    f"(Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\").CommandLine",
                ],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=8,
            )
            return (out or "").strip()
        except Exception:
            return ""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except Exception:
        return ""


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:
        return False


def owned_process(pid: int, marker: str) -> bool:
    if not pid_alive(pid):
        return False
    cmd = process_command(pid).lower().replace("/", "\\")
    root = str(ROOT).lower().replace("/", "\\")
    needle = marker.lower().replace("/", "\\")
    return bool(cmd) and root in cmd and needle in cmd


def read_pid(name: str) -> int:
    try:
        return int((_data() / name).read_text(encoding="utf-8").strip() or "0")
    except Exception:
        return 0


def write_pid(name: str, pid: int) -> None:
    (_data() / name).write_text(str(int(pid)), encoding="utf-8")


def stop_owned(pid_name: str, marker: str) -> bool:
    pid = read_pid(pid_name)
    if not owned_process(pid, marker):
        return False
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.kill(pid, signal.SIGTERM)
        return True
    except Exception:
        return False


def health_ok(timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(HEALTH, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        return bool(payload.get("ok"))
    except Exception:
        return False


def wait_health(seconds: float = 60.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if health_ok():
            return True
        time.sleep(1.0)
    return False


def supervisor_running() -> bool:
    pid = find_owned("vps_runtime.py")
    if pid and pid != os.getpid():
        write_pid("supervisor.pid", pid)
        return True
    return owned_process(read_pid("supervisor.pid"), "vps_runtime.py") and read_pid("supervisor.pid") != os.getpid()


def venv_python() -> Path:
    if sys.platform == "win32":
        return ROOT / ".venv" / "Scripts" / "python.exe"
    return ROOT / ".venv" / "bin" / "python"


def engine_env() -> dict:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["APEX_VPS_SIM_ONLY"] = "1"
    env["HOST"] = "127.0.0.1"
    env["PORT"] = str(PORT)
    env["DATABASE_URL"] = ""
    env["CURSOR_APP_ID"] = ""
    env["BOT_BURNER_PRIVATE_KEY"] = ""
    env["FORCE_SIM_FEED"] = "false"
    return env


def scan_owned(marker: str) -> Optional[list]:
    """Return matching PIDs, or None if the lookup failed or timed out."""
    found = []
    if sys.platform == "win32":
        try:
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | ForEach-Object { '{0}|||{1}' -f $_.ProcessId, $_.CommandLine }"],
                stderr=subprocess.DEVNULL, text=True, timeout=12,
            )
        except Exception:
            return None
        root = str(ROOT).lower()
        needle = marker.lower()
        for line in out.splitlines():
            if "|||" not in line:
                continue
            pid_s, cmd = line.split("|||", 1)
            low = (cmd or "").lower()
            if root in low and needle in low:
                try:
                    pid = int(pid_s)
                except ValueError:
                    continue
                if pid != os.getpid():
                    found.append(pid)
        return found
    proc = Path("/proc")
    root = str(ROOT)
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        cmd = process_command(pid)
        if root in cmd and marker in cmd:
            found.append(pid)
    return found


def find_owned_all(marker: str) -> list:
    found = scan_owned(marker)
    return found or []


def find_owned(marker: str) -> int:
    found = find_owned_all(marker)
    return found[0] if found else 0


def engine_alive() -> bool:
    pid = read_pid("engine.pid")
    return pid_alive(pid)


def should_restart_engine(proc_alive: bool, healthy: bool, unhealthy_for: float) -> bool:
    if not proc_alive:
        return True
    if healthy:
        return False
    return unhealthy_for >= HEALTH_FAIL_SEC


def _pump_log(stream, path: Path) -> None:
    try:
        with open(path, "ab") as out:
            while True:
                chunk = stream.readline()
                if not chunk:
                    break
                out.write(chunk)
                out.flush()
                try:
                    if path.stat().st_size > LOG_CAP:
                        out.close()
                        rotate_log(path)
                        out = open(path, "ab")
                except OSError:
                    pass
    except Exception:
        pass


def start_engine() -> Optional[subprocess.Popen]:
    if engine_alive() and health_ok():
        return None
    if engine_alive():
        return None
    rotate_log(_data() / "engine.log")
    flags = 0
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        [str(venv_python()), str(ROOT / "server.py")],
        cwd=str(ROOT),
        env=engine_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )
    write_pid("engine.pid", proc.pid)
    if proc.stdout is not None:
        import threading
        threading.Thread(target=_pump_log, args=(proc.stdout, _data() / "engine.log"), daemon=True).start()
    return proc


def start_tunnel() -> None:
    exe = ROOT / "cloudflared.exe"
    if sys.platform != "win32":
        exe = ROOT / "cloudflared"
    if not exe.exists():
        return
    if pid_alive(read_pid("tunnel.pid")):
        return
    # A failed process scan must not be treated as "no tunnel".
    scanned = scan_owned("cloudflared")
    if scanned is None:
        return
    if scanned:
        write_pid("tunnel.pid", scanned[0])
        return
    rotate_log(_data() / "tunnel.log")
    logf = open(_data() / "tunnel.log", "ab")
    flags = 0
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        [str(exe), "tunnel", "--url", f"http://127.0.0.1:{PORT}", "--no-autoupdate"],
        cwd=str(ROOT),
        stdout=logf,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )
    write_pid("tunnel.pid", proc.pid)


def refresh_tunnel_link() -> str:
    log = _data() / "tunnel.log"
    text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    url = parse_tunnel_url(text)
    if url:
        (_data() / "tautan_hp.txt").write_text(url + "\n", encoding="utf-8")
        html = (
            "<!doctype html><meta charset=utf-8><title>ApexPump HP</title>"
            "<body style='font-family:sans-serif;padding:24px'>"
            "<h1>Buka di HP</h1>"
            f"<p style='font-size:28px'><a href='{url}'>{url}</a></p>"
            "<p>Tautan ini hanya untuk melihat hasil. Jangan dibagikan.</p>"
            "</body>"
        )
        (_data() / "tautan_hp.html").write_text(html, encoding="utf-8")
    return url


def copy_clipboard(text: str) -> None:
    if not text or sys.platform != "win32":
        return
    try:
        subprocess.run(["clip"], input=text, text=True, check=False)
    except Exception:
        pass


def supervise() -> int:
    _data()
    if supervisor_running():
        print("Supervisor sudah berjalan.")
        return 3
    write_pid("supervisor.pid", os.getpid())
    stop_flag = _data() / "stop.flag"
    unhealthy_since = 0.0
    last_scan = 0.0
    try:
        adopted = scan_owned("server.py")
        if adopted:
            write_pid("engine.pid", adopted[0])
        tunnels = scan_owned("cloudflared")
        if tunnels:
            write_pid("tunnel.pid", tunnels[0])
        while True:
            if stop_flag.exists():
                break
            rotate_log(_data() / "watchdog.log")
            now = time.time()
            alive = engine_alive()
            healthy = health_ok(timeout=2.0) if alive else False
            if healthy:
                unhealthy_since = 0.0
            elif alive and unhealthy_since <= 0:
                unhealthy_since = now
            unhealthy_for = (now - unhealthy_since) if unhealthy_since else 0.0
            if should_restart_engine(alive, healthy, unhealthy_for):
                if alive:
                    write_pid("engine.pid", read_pid("engine.pid"))
                    stop_owned("engine.pid", "server.py")
                    time.sleep(1.0)
                start_engine()
                unhealthy_since = 0.0
            if not pid_alive(read_pid("tunnel.pid")):
                start_tunnel()
            elif (_data() / "tunnel.log").exists() and (_data() / "tunnel.log").stat().st_size > LOG_CAP:
                stop_owned("tunnel.pid", "cloudflared")
                start_tunnel()
            if now - last_scan >= SCAN_EVERY_SEC:
                scanned = scan_owned("cloudflared")
                if scanned:
                    write_pid("tunnel.pid", scanned[0])
                last_scan = now
            refresh_tunnel_link()
            time.sleep(10.0)
    finally:
        for marker, name in (("cloudflared", "tunnel.pid"), ("server.py", "engine.pid")):
            for pid in find_owned_all(marker):
                write_pid(name, pid)
                stop_owned(name, marker)
        try:
            if read_pid("supervisor.pid") == os.getpid():
                (_data() / "supervisor.pid").unlink()
        except OSError:
            pass
    return 0


def disable_autostart() -> None:
    (_data() / "autostart.off").write_text("off\n", encoding="utf-8")
    if sys.platform != "win32":
        return
    subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shortcut = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "ApexPumpSIM.lnk"
    try:
        if shortcut.exists():
            shortcut.unlink()
    except OSError:
        pass


def stop_all() -> int:
    _data()
    (_data() / "stop.flag").write_text("stop\n", encoding="utf-8")
    disable_autostart()
    for marker, name in (
        ("cloudflared", "tunnel.pid"),
        ("server.py", "engine.pid"),
        ("vps_runtime.py", "supervisor.pid"),
        ("jalankan_mesin.bat", "watchdog.pid"),
    ):
        for pid in find_owned_all(marker):
            write_pid(name, pid)
            stop_owned(name, marker)
    print("Mesin paket ini dihentikan.")
    return 0


def show_link() -> int:
    url = refresh_tunnel_link()
    if not url:
        print("Tautan HP belum muncul. Buka dashboard di VPS: http://127.0.0.1:%s" % PORT)
        return 1
    print(url)
    copy_clipboard(url)
    print("Tautan disalin jika clipboard Windows tersedia.")
    print("Atau buka file .data\\tautan_hp.html di VPS.")
    return 0


def is_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def register_autostart() -> int:
    """One per-user logon autostart. Do not run as SYSTEM."""
    if sys.platform != "win32":
        print("Autostart Windows dilewati di sistem ini.")
        return 0
    try:
        (_data() / "autostart.off").unlink()
    except OSError:
        pass
    startup = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "ApexPumpSIM.lnk"
    try:
        if startup.exists():
            startup.unlink()
    except OSError:
        pass
    subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    launcher = str(ROOT / "MULAI_TERSEMBUNYI.vbs")
    tr = f'wscript.exe "{launcher}"'
    created = subprocess.run(
        ["schtasks", "/Create", "/TN", TASK_NAME, "/SC", "ONLOGON", "/RL", "LIMITED", "/F", "/TR", tr],
        capture_output=True, text=True,
    )
    if created.returncode == 0:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "$t=Get-ScheduledTask -TaskName 'ApexPumpSIM' -ErrorAction SilentlyContinue;"
             "if($t){$t.Settings.ExecutionTimeLimit='PT0S'; $t.Settings.DisallowStartIfOnBatteries=$false;"
             "Set-ScheduledTask -InputObject $t | Out-Null}"],
            capture_output=True, text=True,
        )
        print("Autostart: setelah login Windows.")
        return 0
    # Some locked-down accounts cannot create scheduled tasks. One Startup shortcut is the fallback.
    try:
        startup_dir = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        startup_dir.mkdir(parents=True, exist_ok=True)
        shortcut = startup_dir / "ApexPumpSIM.lnk"
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "$s=(New-Object -ComObject WScript.Shell).CreateShortcut('" + str(shortcut).replace("'", "''") + "');"
             "$s.TargetPath='wscript.exe';"
             "$s.Arguments='\"" + launcher.replace("'", "''") + "\"';"
             "$s.WorkingDirectory='" + str(ROOT).replace("'", "''") + "';"
             "$s.Save()"],
            check=False,
        )
        if shortcut.exists():
            print("Autostart: shortcut login Windows.")
            return 0
    except Exception:
        pass
    print("Gagal mendaftarkan autostart.")
    return 1


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "supervise"
    if cmd == "supervise":
        return supervise()
    if cmd == "stop":
        return stop_all()
    if cmd == "wait-health":
        ok = wait_health(70.0)
        if ok:
            print("HEALTH_OK")
            return 0
        print("HEALTH_FAIL")
        print(str(_data() / "engine.log"))
        return 1
    if cmd == "show-link":
        return show_link()
    if cmd == "is-running":
        return 0 if supervisor_running() or health_ok() else 1
    if cmd == "register-autostart":
        return register_autostart()
    if cmd == "parse-url":
        print(parse_tunnel_url(sys.stdin.read()))
        return 0
    print("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
